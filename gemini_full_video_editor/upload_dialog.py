"""Review-then-upload window shared by every tool: check the list, fix titles/descriptions,
pick privacy/playlist, confirm, and the videos go to YouTube one after another."""

from __future__ import annotations

import json
import io
import queue
import threading
import traceback
import webbrowser
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from typing import Any, Sequence

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

from . import i18n
from .api_keys import KeyPicker
from .ui_fit import scroll_body
from .settings import SettingsStore
from .thumbnail_gen import (
    THUMBNAIL_MODELS,
    ThumbnailGenerator,
    fallback_prompt,
    import_legacy_fal_key,
    is_vertical,
    provider_of,
    thumbnail_path,
)
from .youtube_upload import (
    CATEGORIES,
    PRIVACY,
    SETTINGS_PATH,
    TITLE_LIMIT,
    Account,
    OAuthClient,
    UploadItem,
    UploadOptions,
    VIDEO_LANGUAGES,
    YouTubeUploader,
    add_account,
    clean_tags,
    file_key,
    load_accounts,
    load_clients,
    load_history,
    remember_upload,
    remove_account,
    save_accounts,
    save_clients,
    studio_url,
    sync_account,
)
from . import facebook_zernio, sidecar_meta, tiktok_upload, x_upload, zernio_upload
from .zernio_upload import ZernioAccount, ZernioStop, ZernioTikTokClient
from .media_utils import probe_media
from .metadata_export import to_json, to_text, video_record
from .tiktok_upload import PENDING_LIMIT as TIKTOK_PENDING_LIMIT
from .tiktok_upload import TIKTOK_GUIDE, TikTokAccount, TikTokClient, TikTokLimitError
from .x_upload import PREMIUM_TEXT_LIMIT, TEXT_LIMIT, X_GUIDE, XAccount, XClient, default_post_text, weighted_length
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
# AI thumbnails generated at the same time (Gemini/fal.ai rate limits stay comfortable at ~4).
DEFAULT_THUMB_WORKERS = 4
MAX_THUMB_WORKERS = 5
CHECK = "☑"
UNCHECK = "☐"


def size_text(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return "?"
    return f"{size / 1024 / 1024:.0f} MB" if size >= 1024 * 1024 else f"{size / 1024:.0f} KB"


def find_thumbnail(video: Path) -> Path | None:
    """An image next to the video with the same name (or the name of the video it was made from,
    for `<name>_music.mp4` and the like) is used as its thumbnail."""
    return sidecar_meta.find_thumbnail(video)


def open_upload_dialog(parent: tk.Misc, items: Sequence[UploadItem], source: str = "") -> None:
    if not items:
        messagebox.showinfo(
            "Chưa có video", "Chưa có video nào đã xuất để upload.", parent=parent
        )
        return
    UploadDialog(tk.Toplevel(parent), list(items), source)


FB_KIND_AUTO = "auto"
FB_KIND_REEL = "reel"
FB_KIND_FEED = "feed"
FB_KIND_LABELS = {
    FB_KIND_AUTO: "Tự động: video dọc 3–90 giây = Reel, còn lại = video thường",
    FB_KIND_REEL: "Luôn đăng Reel",
    FB_KIND_FEED: "Luôn đăng video thường (bảng tin)",
}


class UploadDialog:
    def __init__(self, window: tk.Toplevel, items: list[UploadItem], source: str):
        self.window = window
        self.window.title(f"Upload YouTube / X / TikTok / Facebook{' - ' + source if source else ''}")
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

        # Path of the chosen project's OAuth client JSON (saved as "client_secret").
        self.secret_var = tk.StringVar()
        self.clients: list[OAuthClient] = []
        self.client: OAuthClient | None = None
        self.client_var = tk.StringVar()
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
        self.thumb_model_var = tk.StringVar(value=next(iter(THUMBNAIL_MODELS)))
        self.thumb_workers_var = tk.StringVar(value=str(DEFAULT_THUMB_WORKERS))
        self.gemini_key_var = tk.StringVar()
        self.fal_key_var = tk.StringVar()
        self.preview_image: Any = None
        # Platforms: each ticked video goes to every platform switched on here.
        self.youtube_on_var = tk.BooleanVar(value=True)
        self.x_on_var = tk.BooleanVar(value=False)
        self.x_premium_var = tk.BooleanVar(value=False)
        self.x_accounts: list[XAccount] = []
        self.x_account: XAccount | None = None
        self.x_client: XClient | None = None
        self.x_account_var = tk.StringVar()
        self.x_status_var = tk.StringVar(value="Chưa đăng nhập X")
        self.x_count_var = tk.StringVar()
        self._saved_x_account = ""
        self.tiktok_on_var = tk.BooleanVar(value=False)
        self.tiktok_accounts: list[TikTokAccount] = []
        self.tiktok_account: TikTokAccount | None = None
        self.tiktok_client: TikTokClient | ZernioTikTokClient | None = None
        # iid -> (caption, scheduled time) fixed when Upload is pressed (Zernio TikTok posts).
        self._tiktok_plan: dict[str, tuple[str, str]] = {}
        self.tiktok_account_var = tk.StringVar()
        self.tiktok_status_var = tk.StringVar(value="Chưa đăng nhập TikTok")
        self._saved_tiktok_account = ""
        # Facebook Page through Zernio (same API key as TikTok via Zernio).
        self.fb_on_var = tk.BooleanVar(value=False)
        self.fb_pages: list[facebook_zernio.FacebookPage] = facebook_zernio.load_pages()
        self.fb_page_var = tk.StringVar()
        self.fb_kind_var = tk.StringVar(value=FB_KIND_LABELS[FB_KIND_AUTO])
        self.fb_status_var = tk.StringVar(value="")
        self._saved_fb_page = ""
        # iid -> (caption, scheduled time) fixed when Upload is pressed.
        self._fb_plan: dict[str, tuple[str, str]] = {}
        self._fb_run_page: facebook_zernio.FacebookPage | None = None
        self._fb_run_kind = FB_KIND_AUTO
        # Platforms whose account is connecting right now ("youtube", "x", "tiktok").
        self._connecting: set[str] = set()
        self.status_var = tk.StringVar(value="Kiểm tra danh sách, sửa nếu cần, rồi bấm Upload.")

        self._build_ui()
        self._load_settings()
        history = load_history()
        x_history = x_upload.load_history()
        tiktok_history = tiktok_upload.load_history()
        for item in items:
            item.thumbnail = item.thumbnail or find_thumbnail(item.path)
            previous = history.get(file_key(item.path))
            if previous:
                item.video_id = str(previous.get("video_id", ""))
                item.publish_at = str(previous.get("publish_at", ""))
                item.status = f"Đã up trước đó ({previous.get('uploaded_at', '')[:10]})"
            posted = x_history.get(file_key(item.path))
            if posted:
                item.x_post_id = str(posted.get("post_id", ""))
                item.x_status = f"Đã đăng trước đó ({posted.get('posted_at', '')[:10]})"
            draft = tiktok_history.get(file_key(item.path))
            if draft:
                item.tiktok_publish_id = str(draft.get("publish_id", ""))
                item.tiktok_status = f"Đã gửi draft trước đó ({draft.get('sent_at', '')[:10]})"
            fb_post = facebook_zernio.last_post(item.path)
            if fb_post:
                item.fb_post_id = str(fb_post.get("post_id", ""))
                item.fb_status = f"Đã đăng trước đó ({str(fb_post.get('sent_at', ''))[:10]})"
            if not self._pending(item):
                # Already on every chosen platform: unticked so it is not posted twice by accident.
                item.selected = False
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
        self.window.after(300, self._load_x_accounts)
        self.window.after(400, self._load_tiktok_accounts)
        self.window.after(450, self._fill_fb_pages)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        main = ttk.Frame(scroll_body(self.window), padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        # The video list + Title/Description never get squeezed below this (the page scrolls instead).
        main.rowconfigure(2, weight=1, minsize=420)

        top = ttk.Frame(main)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=3)
        top.columnconfigure(1, weight=2)
        account = ttk.LabelFrame(
            top,
            labelwidget=ttk.Checkbutton(
                top, text="Đăng lên YouTube (YouTube Data API v3)", variable=self.youtube_on_var,
                command=self._on_platforms_changed,
            ),
            padding=6,
        )
        account.grid(row=0, column=0, rowspan=3, sticky="nsew")
        account.columnconfigure(1, weight=1)
        self._build_x_account(top)
        self._build_tiktok_account(top)
        self._build_fb_account(top)
        ttk.Label(account, text="Tài khoản").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.account_combo = ttk.Combobox(account, textvariable=self.account_var, state="readonly")
        self.account_combo.grid(row=0, column=1, sticky="ew")
        self.account_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_account_selected())
        self.login_button = ttk.Button(account, text="Thêm tài khoản...", command=self._add_account)
        self.login_button.grid(row=0, column=2, padx=(6, 0))
        ttk.Button(account, text="Ghi chú...", command=self._edit_note).grid(row=0, column=3, padx=(6, 0))
        ttk.Button(account, text="Xóa", command=self._remove_account).grid(row=0, column=4, padx=(6, 0))
        ttk.Label(account, text="Project API").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(4, 0))
        self.client_combo = ttk.Combobox(account, textvariable=self.client_var, state="readonly")
        self.client_combo.grid(row=1, column=1, sticky="ew", pady=(4, 0))
        self.client_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_client_selected())
        ttk.Button(account, text="Thêm file JSON...", command=self._add_client).grid(
            row=1, column=2, padx=(6, 0), pady=(4, 0)
        )
        ttk.Button(account, text="Ghi chú...", command=self._edit_client_note).grid(
            row=1, column=3, padx=(6, 0), pady=(4, 0)
        )
        ttk.Button(account, text="Xóa", command=self._remove_client).grid(row=1, column=4, padx=(6, 0), pady=(4, 0))
        ttk.Label(account, text="Kênh:").grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Label(account, textvariable=self.channel_var, font=("Segoe UI", 10, "bold")).grid(
            row=2, column=1, columnspan=4, sticky="w", pady=(4, 0)
        )
        ttk.Label(
            account,
            text="Mỗi project Google Cloud (1 file OAuth JSON) có quota riêng ~6 video/ngày: thêm nhiều project, "
            "chọn project trước khi upload. Kênh đăng nhập 1 lần cho mỗi project. Hết quota giữa chừng thì tool "
            "tự chuyển sang project khác đã đăng nhập kênh này.",
            foreground="#666",
            wraplength=640,
        ).grid(row=3, column=0, columnspan=5, sticky="w", pady=(4, 0))
        ttk.Button(
            account, text="Tìm video trên kênh này...", command=self._load_channel_videos
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))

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
        ttk.Label(row2, text="Ngôn ngữ video").pack(side="left", padx=(12, 4))
        # Editable: pick from the list or type any other YouTube language code.
        ttk.Combobox(row2, textvariable=self.language_var, values=list(VIDEO_LANGUAGES.values()), width=30).pack(
            side="left"
        )

        plan = ttk.LabelFrame(opts, text="Lên lịch đăng hàng loạt", padding=4)
        plan.pack(fill="x", pady=(6, 0))
        line = ttk.Frame(plan)
        line.pack(fill="x")
        ttk.Checkbutton(
            line, text="Lên lịch (YouTube: Riêng tư rồi tự công khai; TikTok qua Zernio, Facebook: tự đăng đúng giờ)",
            variable=self.schedule_on_var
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
            left, columns=("up", "file", "title", "schedule", "size", "status", "x", "tiktok", "fb"), show="headings", selectmode="extended"
        )
        for column, title, width in (
            ("up", "Up", 40),
            ("file", "File", 170),
            ("title", "Title", 230),
            ("schedule", "Lịch đăng", 130),
            ("size", "Dung lượng", 70),
            ("status", "YouTube", 160),
            ("x", "X", 130),
            ("tiktok", "TikTok", 130),
            ("fb", "Facebook", 130),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column in {"title", "status", "x", "tiktok", "fb"}, anchor="center" if column == "up" else "w")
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
        ttk.Label(bar, text="Click ô Up hoặc phím Space để tick; double-click = mở video trên Studio (cột X = mở bài X)").pack(
            side="left", padx=(10, 0)
        )
        export = ttk.Frame(left)
        export.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Label(export, text="Xuất title/description (video đã tick, không tick = tất cả):").pack(side="left")
        ttk.Button(export, text="Copy JSON", command=lambda: self._export("json")).pack(side="left", padx=(6, 0))
        ttk.Button(export, text="Copy text", command=lambda: self._export("text")).pack(side="left", padx=(4, 0))
        ttk.Button(export, text="Lưu file...", command=lambda: self._export("file")).pack(side="left", padx=(4, 0))
        panes.add(left, weight=3)

        selected = ttk.LabelFrame(panes, text="Video đang chọn", padding=6)
        # Two tabs: on a small screen one long column squeezed the Description box to nothing.
        tabs = ttk.Notebook(selected)
        tabs.pack(fill="both", expand=True)
        right = ttk.Frame(tabs, padding=6)
        right.columnconfigure(1, weight=1)
        right.rowconfigure(2, weight=1, minsize=90)
        thumb_tab = ttk.Frame(tabs, padding=6)
        thumb_tab.columnconfigure(1, weight=1)
        tabs.add(right, text="Title / Description")
        tabs.add(thumb_tab, text="Thumbnail")
        ttk.Label(right, text="Title").grid(row=0, column=0, sticky="w", padx=(0, 6))
        title_entry = ttk.Entry(right, textvariable=self.title_var)
        title_entry.grid(row=0, column=1, sticky="ew")
        ttk.Label(right, textvariable=self.title_count_var).grid(row=0, column=2, padx=(6, 0))
        self.title_var.trace_add("write", lambda *_: self._commit())
        ttk.Label(right, text="Tags").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(6, 0))
        ttk.Entry(right, textvariable=self.tags_var).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        self.tags_var.trace_add("write", lambda *_: self._commit())
        ttk.Label(right, text="Description").grid(row=2, column=0, sticky="nw", padx=(0, 6), pady=(6, 0))
        self.desc_text = scrolledtext.ScrolledText(right, wrap="word", height=8)
        self.desc_text.grid(row=2, column=1, columnspan=2, sticky="nsew", pady=(6, 0))
        self.desc_text.bind("<KeyRelease>", lambda _e: self._commit())
        self.desc_text.bind("<FocusOut>", lambda _e: self._commit())  # e.g. pasted with the mouse
        ttk.Label(right, text="Bài X").grid(row=3, column=0, sticky="nw", padx=(0, 6), pady=(6, 0))
        self.x_text = tk.Text(right, wrap="word", height=3)
        self.x_text.grid(row=3, column=1, sticky="ew", pady=(6, 0))
        self.x_text.bind("<KeyRelease>", lambda _e: self._commit())
        ttk.Label(right, textvariable=self.x_count_var).grid(row=3, column=2, sticky="nw", padx=(6, 0), pady=(6, 0))
        ttk.Button(right, text="Đổi file video...", command=self._change_file).grid(
            row=4, column=1, sticky="w", pady=(6, 0)
        )
        ttk.Label(thumb_tab, text="Thumbnail").grid(row=4, column=0, sticky="w", padx=(0, 6))
        thumb = ttk.Frame(thumb_tab)
        thumb.grid(row=4, column=1, columnspan=2, sticky="ew")
        ttk.Entry(thumb, textvariable=self.thumb_var, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(thumb, text="Chọn ảnh...", command=self._choose_thumb).pack(side="left", padx=(6, 0))
        ttk.Button(thumb, text="Bỏ", command=self._clear_thumb).pack(side="left", padx=(4, 0))
        self._build_thumbnail_ai(thumb_tab)
        ttk.Label(
            thumb_tab,
            text="Ảnh cùng tên video (.jpg/.png) tự làm thumbnail. Thumbnail riêng cần kênh đã xác minh SĐT.",
            foreground="#666",
            wraplength=420,
        ).grid(row=7, column=0, columnspan=3, sticky="w", pady=(6, 0))
        panes.add(selected, weight=2)

        actions = ttk.Frame(main)
        actions.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.upload_button = ttk.Button(actions, text="Upload", command=self._start)
        self.upload_button.pack(side="left")
        self.stop_button = ttk.Button(actions, text="Dừng", command=self._stop, state="disabled")
        self.stop_button.pack(side="left", padx=(6, 0))
        self.progress = ttk.Progressbar(actions, mode="determinate", maximum=100, length=260)
        self.progress.pack(side="right")
        ttk.Label(main, textvariable=self.status_var).grid(row=4, column=0, sticky="w", pady=(6, 0))

    def _build_thumbnail_ai(self, right: ttk.Frame) -> None:
        box = ttk.LabelFrame(right, text="Tạo thumbnail bằng AI (từ prompt Gemini đã viết)", padding=6)
        box.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        box.columnconfigure(0, weight=1)
        self.prompt_text = scrolledtext.ScrolledText(box, wrap="word", height=5)
        self.prompt_text.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.prompt_text.bind("<KeyRelease>", lambda _e: self._commit())
        line = ttk.Frame(box)
        line.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        ttk.Label(line, text="Model").pack(side="left")
        model = ttk.Combobox(
            line, textvariable=self.thumb_model_var, values=list(THUMBNAIL_MODELS), state="readonly", width=34
        )
        model.pack(side="left", padx=(4, 8))
        model.bind("<<ComboboxSelected>>", lambda _e: self._show_key_picker())
        ttk.Label(line, text="Song song").pack(side="left")
        ttk.Spinbox(line, from_=1, to=MAX_THUMB_WORKERS, textvariable=self.thumb_workers_var, width=3).pack(
            side="left", padx=(4, 8)
        )
        import_legacy_fal_key()
        self.key_pickers = {
            "gemini": KeyPicker(line, self.gemini_key_var, "gemini", width=22),
            "fal": KeyPicker(line, self.fal_key_var, "fal", width=22),
        }
        buttons = ttk.Frame(box)
        buttons.grid(row=2, column=0, sticky="nw", pady=(4, 0))
        self.thumb_one_button = ttk.Button(
            buttons, text="Tạo thumbnail cho video này", command=lambda: self._start_thumbnails(current=True)
        )
        self.thumb_one_button.pack(anchor="w")
        self.thumb_all_button = ttk.Button(
            buttons, text="Tạo cho video đã tick chưa có ảnh", command=lambda: self._start_thumbnails(current=False)
        )
        self.thumb_all_button.pack(anchor="w", pady=(4, 0))
        self.thumb_reupload_button = ttk.Button(
            buttons, text="Tạo + tải lại thumbnail cho video đã tick", command=self._start_thumbnail_reupload
        )
        self.thumb_reupload_button.pack(anchor="w", pady=(4, 0))
        ttk.Label(
            buttons, text="Prompt trống = tạo theo title.\nẢnh lưu cạnh video: <tên>_thumbnail.jpg", foreground="#666"
        ).pack(anchor="w", pady=(4, 0))
        self.preview_label = ttk.Label(box)
        self.preview_label.grid(row=2, column=1, sticky="ne", pady=(4, 0))
        self._show_key_picker()

    def _show_key_picker(self) -> None:
        provider = provider_of(self.thumb_model_var.get())
        for name, picker in self.key_pickers.items():
            if name == provider:
                picker.pack(side="left", fill="x", expand=True)
            else:
                picker.pack_forget()

    def _show_preview(self, path: Path | None) -> None:
        """Small preview of the thumbnail; needs Pillow, silently skipped otherwise."""
        self.preview_image = None
        try:
            from PIL import Image, ImageTk

            if path and path.is_file():
                with Image.open(path) as image:
                    image.thumbnail((240, 160))
                    self.preview_image = ImageTk.PhotoImage(image)
        except Exception:
            self.preview_image = None
        self.preview_label.configure(image=self.preview_image or "")

    # ---------- settings ----------
    def _load_settings(self) -> None:
        data = self.settings.load()
        self.secret_var.set(str(data.get("client_secret", "")))
        self.privacy_var.set(PRIVACY.get(str(data.get("privacy", "")), PRIVACY["private"]))
        self.category_var.set(CATEGORIES.get(str(data.get("category", "")), CATEGORIES["22"]))
        self.kids_var.set(bool(data.get("made_for_kids", False)))
        self.notify_var.set(bool(data.get("notify", False)))
        code = str(data.get("language", ""))
        self.language_var.set(VIDEO_LANGUAGES.get(code, code))
        if data.get("thumbnail_model") in THUMBNAIL_MODELS:
            self.thumb_model_var.set(str(data["thumbnail_model"]))
            self._show_key_picker()
        self.thumb_workers_var.set(str(data.get("thumbnail_workers", DEFAULT_THUMB_WORKERS)))
        self._saved_playlist = str(data.get("playlist_id", ""))
        self._saved_account = str(data.get("last_account", ""))
        self.youtube_on_var.set(bool(data.get("youtube_on", True)))
        self.x_on_var.set(bool(data.get("x_on", False)))
        self.x_premium_var.set(bool(data.get("x_premium", False)))
        self._saved_x_account = str(data.get("last_x_account", ""))
        self.tiktok_on_var.set(bool(data.get("tiktok_on", False)))
        self._saved_tiktok_account = str(data.get("last_tiktok_account", ""))
        self.fb_on_var.set(bool(data.get("fb_on", False)))
        self._saved_fb_page = str(data.get("last_fb_page", ""))
        if data.get("fb_kind") in FB_KIND_LABELS:
            self.fb_kind_var.set(FB_KIND_LABELS[str(data["fb_kind"])])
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
                "language": self._language(),
                "thumbnail_model": self.thumb_model_var.get(),
                "thumbnail_workers": self._thumb_workers(),
                "playlist_id": self.playlist_ids.get(self.playlist_var.get(), ""),
                "last_account": self.account.channel_id if self.account else self._saved_account,
                "youtube_on": self.youtube_on_var.get(),
                "x_on": self.x_on_var.get(),
                "x_premium": self.x_premium_var.get(),
                "last_x_account": self.x_account.user_id if self.x_account else self._saved_x_account,
                "tiktok_on": self.tiktok_on_var.get(),
                "last_tiktok_account": self.tiktok_account.open_id if self.tiktok_account else self._saved_tiktok_account,
                "fb_on": self.fb_on_var.get(),
                "last_fb_page": self._fb_page().key if self._fb_page() else self._saved_fb_page,
                "fb_kind": self._key(FB_KIND_LABELS, self.fb_kind_var.get(), FB_KIND_AUTO),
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
    # ----- projects (OAuth client JSON = own daily quota) -----
    def _load_clients(self) -> None:
        extra = [self.secret_var.get()] + [account.client_secret for account in self.accounts]
        self.clients = load_clients([path for path in extra if path])
        saved = self.secret_var.get().strip().strip('"')
        self.client = next(
            (c for c in self.clients if saved and Path(c.path) == Path(saved)), self.clients[0] if self.clients else None
        )
        self._refresh_clients()

    def _refresh_clients(self) -> None:
        self.client_combo.configure(values=[client.label() for client in self.clients])
        self.client_var.set(self.client.label() if self.client in self.clients else "")
        self.secret_var.set(self.client.path if self.client else "")

    def _on_client_selected(self) -> None:
        index = self.client_combo.current()
        if not 0 <= index < len(self.clients) or self.clients[index] is self.client:
            return
        self.client = self.clients[index]
        self._refresh_clients()
        self._save_settings()
        if self.account:
            self.uploader = None
            self._select_account(self.account, ask_login=True)

    def _add_client(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.window, title="File OAuth client (JSON) từ Google Cloud", filetypes=(("JSON", "*.json"),)
        )
        if not path:
            return
        client = OAuthClient(str(Path(path)))
        if not client.client_id:
            messagebox.showerror(
                "Không phải OAuth client",
                "File này không có client_id. Tải đúng file: Google Cloud → Credentials → OAuth client ID "
                "(Desktop app) → Download JSON.",
                parent=self.window,
            )
            return
        existing = next((c for c in self.clients if c.client_id == client.client_id), None)
        if existing is None:
            note = simpledialog.askstring(
                "Ghi chú project", "Ghi chú cho project này (ví dụ: Project 2 - kênh tiếng Anh):", parent=self.window
            )
            client.note = (note or "").strip()
            self.clients.append(client)
            save_clients(self.clients)
            existing = client
        self.client_combo.configure(values=[c.label() for c in self.clients])
        self.client_combo.current(self.clients.index(existing))
        self._on_client_selected()

    def _edit_client_note(self) -> None:
        if not self.client:
            return
        note = simpledialog.askstring(
            "Ghi chú project", "Ghi chú cho project này:", initialvalue=self.client.note, parent=self.window
        )
        if note is not None:
            self.client.note = note.strip()
            save_clients(self.clients)
            self._refresh_clients()

    def _remove_client(self) -> None:
        if not self.client or (self.worker and self.worker.is_alive()):
            return
        if not messagebox.askyesno(
            "Xóa project",
            f"Bỏ \"{self.client.label()}\" khỏi danh sách? (file JSON trên máy giữ nguyên)",
            parent=self.window,
        ):
            return
        self.clients.remove(self.client)
        save_clients(self.clients)
        self.client = self.clients[0] if self.clients else None
        self._refresh_clients()
        self._save_settings()
        if self.account:
            self.uploader = None
            self._select_account(self.account)

    def _next_project(self, tried: set[str]) -> bool:
        """Worker thread, after quotaExceeded: go on with another project this channel is
        logged in with. False when none is left."""
        account = self.account
        if account is None:
            return False
        for client in self.clients:
            if client.client_id in tried or not account.has_token(client):
                continue
            tried.add(client.client_id)
            try:
                uploader = YouTubeUploader(Path(client.path), self._log, account.token_for(client))
                uploader.authorize(interactive=False)
            except Exception as exc:
                self._log(f"Project {client.note or client.project}: không dùng được ({exc})")
                continue
            old = (self.client.note or self.client.project) if self.client else "?"
            self._log(f"Project {old} hết quota → chuyển sang project {client.note or client.project}")
            self.uploader = uploader
            self.events.put(("client_switched", client))
            return True
        return False

    def _load_accounts(self) -> None:
        self.accounts = load_accounts()
        self._load_clients()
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
        """The chosen project; without one, the JSON the channel last used."""
        if self.client:
            return Path(self.client.path)
        raw = account.client_secret if account and account.client_secret else ""
        return Path(raw.strip().strip('"'))

    def _select_account(self, account: Account, ask_login: bool = False) -> None:
        """Use a saved channel: its token logs in silently, no browser."""
        if self.worker and self.worker.is_alive():
            self._refresh_accounts()
            return
        if not self.youtube_on_var.get():
            # Connected only when YouTube is ticked (no network call for an unused platform).
            self.account, self.uploader = account, None
            self._refresh_accounts()
            self.channel_var.set(f"{account.channel}: tick 'Đăng lên YouTube' để kết nối")
            return
        client = self.client
        if client and not account.has_token(client):
            other = next((c for c in self.clients if account.has_token(c)), None)
            if other and not ask_login:
                # Opening the window / picking a channel: use a project this channel already has.
                self.client = client = other
                self._refresh_clients()
            else:
                self.account, self.uploader = account, None
                self._refresh_accounts()
                self.channel_var.set(f"{account.channel}: chưa đăng nhập với project này")
                if ask_login and messagebox.askyesno(
                    "Đăng nhập với project này",
                    f"Kênh \"{account.label()}\" chưa đăng nhập với project \"{client.note or client.project}\".\n\n"
                    "Mở trình duyệt đăng nhập 1 lần (chọn đúng kênh này)?",
                    parent=self.window,
                ):
                    self._run_worker(self._add_account_job, Path(client.path))
                return
        try:
            uploader = YouTubeUploader(self._secret_for(account), self._log, account.token_for(client))
        except RuntimeError as exc:
            messagebox.showerror("Thiếu thư viện", str(exc), parent=self.window)
            self.channel_var.set("Thiếu thư viện YouTube API")
            return
        self.account = account
        self.uploader = None
        self._refresh_accounts()
        self.channel_var.set(f"Đang kết nối {account.channel}...")
        self._save_settings()
        self._connecting.add("youtube")
        # Not the shared worker: a slow / unreachable Google must not lock the X and TikTok buttons.
        threading.Thread(target=self._login_job, args=(account, uploader), daemon=True).start()

    def _login_job(self, account: Account, uploader: YouTubeUploader) -> None:
        try:
            uploader.authorize(interactive=False)
        except (OSError, TimeoutError) as exc:
            # Network down / Google unreachable: the token is fine, logging in again would not help.
            self.events.put(("youtube_error", (account, f"Không kết nối được tới Google (mạng?): {exc}")))
            return
        except Exception as exc:
            # Token revoked/expired for good: offer a fresh browser login for this channel.
            self.events.put(("relogin", (account, str(exc))))
            return
        try:
            sync_account(account, uploader, self.accounts)
            self._connected(account, uploader, background=True)
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("youtube_error", (account, str(exc))))

    def _connected(self, account: Account, uploader: YouTubeUploader, background: bool = False) -> None:
        playlists = uploader.playlists()
        self.events.put(("connected", (account, uploader, playlists, background)))

    def _load_channel_videos(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        if not self.uploader or not self.account:
            messagebox.showerror("Chưa kết nối YouTube", "Chọn kênh và chờ kết nối xong trước.", parent=self.window)
            return
        self._run_worker(self._channel_videos_job, self.account, self.uploader)

    def _channel_videos_job(self, account: Account, uploader: YouTubeUploader) -> None:
        videos = uploader.channel_videos()
        videos.sort(key=lambda video: str(video.get("published_at", "")), reverse=True)

        def load_preview(video: dict[str, Any]) -> tuple[dict[str, Any], bytes | None]:
            url = str(video.get("thumbnail_url", ""))
            if not url:
                return video, None
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "VideoAI/1.0"})
                with urllib.request.urlopen(request, timeout=8) as response:
                    return video, response.read(2 * 1024 * 1024)
            except Exception:
                return video, None

        # The newest 100 get inline previews; keep the channel list quick for large channels.
        with ThreadPoolExecutor(max_workers=8) as pool:
            for video, image_bytes in pool.map(load_preview, videos[:100]):
                video["preview_bytes"] = image_bytes
        self.events.put(("channel_videos", (account, uploader, videos)))

    def _add_account(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        if self.client is None:
            messagebox.showinfo(
                "Thêm project",
                "Thêm file OAuth client JSON (tải từ Google Cloud) trước khi thêm tài khoản.",
                parent=self.window,
            )
            self._add_client()
            return
        secret = Path(self.client.path)
        if not secret.is_file():
            messagebox.showerror("Không thấy file", f"Không tìm thấy file JSON:\n{secret}", parent=self.window)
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

    # ---------- X (Twitter) ----------
    def _build_x_account(self, top: ttk.Frame) -> None:
        box = ttk.LabelFrame(
            top,
            labelwidget=ttk.Checkbutton(
                top, text="Đăng lên X (Twitter)", variable=self.x_on_var, command=self._on_platforms_changed
            ),
            padding=6,
        )
        box.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="Tài khoản").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.x_combo = ttk.Combobox(box, textvariable=self.x_account_var, state="readonly")
        self.x_combo.grid(row=0, column=1, sticky="ew")
        self.x_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_x_account_selected())
        self.x_login_button = ttk.Button(box, text="Thêm tài khoản X...", command=self._add_x_account)
        self.x_login_button.grid(row=0, column=2, padx=(6, 0))
        ttk.Button(box, text="Xóa", command=self._remove_x_account).grid(row=0, column=3, padx=(6, 0))
        line = ttk.Frame(box)
        line.grid(row=1, column=0, columnspan=4, sticky="w", pady=(4, 0))
        ttk.Button(line, text="Cài đặt X + hướng dẫn...", command=self._x_settings).pack(side="left")
        ttk.Checkbutton(
            line, text="X Premium (bài dài hơn 280 ký tự)", variable=self.x_premium_var, command=self._update_x_count
        ).pack(side="left", padx=(8, 0))
        ttk.Label(box, textvariable=self.x_status_var, font=("Segoe UI", 10, "bold")).grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(4, 0)
        )
        ttk.Label(
            box,
            text="X không hẹn giờ được: bài đăng ngay khi upload. Lần đầu bấm 'Cài đặt X + hướng dẫn...'.",
            foreground="#666",
            wraplength=420,
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))

    def _x_settings(self) -> None:
        window = tk.Toplevel(self.window)
        window.title("Cài đặt X (Twitter)")
        window.geometry("760x620")
        window.transient(self.window)
        frame = ttk.Frame(window, padding=10)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(0, weight=1)
        guide = scrolledtext.ScrolledText(frame, wrap="word", height=22)
        guide.grid(row=0, column=0, columnspan=3, sticky="nsew")
        guide.insert("1.0", i18n.translate(X_GUIDE))
        guide.configure(state="disabled")
        client_id, client_secret = x_upload.load_app()
        id_var = tk.StringVar(value=client_id)
        secret_var = tk.StringVar(value=client_secret)
        ttk.Label(frame, text="Client ID").grid(row=1, column=0, sticky="w", pady=(8, 0), padx=(0, 6))
        ttk.Entry(frame, textvariable=id_var).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(frame, text="Client Secret").grid(row=2, column=0, sticky="w", pady=(4, 0), padx=(0, 6))
        secret_entry = ttk.Entry(frame, textvariable=secret_var, show="*")
        secret_entry.grid(row=2, column=1, sticky="ew", pady=(4, 0))
        show = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame, text="Hiện", variable=show, command=lambda: secret_entry.configure(show="" if show.get() else "*")
        ).grid(row=2, column=2, padx=(6, 0), pady=(4, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Button(
            buttons, text="Mở developer.x.com", command=lambda: webbrowser.open("https://developer.x.com/en/portal/dashboard")
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="Copy Callback URI",
            command=lambda: (window.clipboard_clear(), window.clipboard_append(x_upload.REDIRECT_URI)),
        ).pack(side="left", padx=(6, 0))

        def save() -> None:
            if not id_var.get().strip() or not secret_var.get().strip():
                messagebox.showerror("Thiếu thông tin", "Dán đủ Client ID và Client Secret.", parent=window)
                return
            x_upload.save_app(id_var.get(), secret_var.get())
            window.destroy()
            if not self.x_accounts:
                self.x_status_var.set("Đã lưu. Bấm 'Thêm tài khoản X...' để đăng nhập.")

        ttk.Button(buttons, text="Lưu", command=save).pack(side="left", padx=(6, 0))

    def _load_x_accounts(self) -> None:
        self.x_accounts = x_upload.load_accounts()
        self._refresh_x_accounts()
        if not self.x_accounts:
            client_id, _secret = x_upload.load_app()
            self.x_status_var.set(
                "Chưa có tài khoản X: bấm 'Thêm tài khoản X...'"
                if client_id
                else "Chưa cài đặt X: bấm 'Cài đặt X + hướng dẫn...'"
            )
            return
        saved = next((a for a in self.x_accounts if a.user_id == self._saved_x_account), self.x_accounts[0])
        self._select_x_account(saved)

    def _refresh_x_accounts(self) -> None:
        self.x_combo.configure(values=[a.label() for a in self.x_accounts])
        self.x_account_var.set(self.x_account.label() if self.x_account in self.x_accounts else "")

    def _on_x_account_selected(self) -> None:
        account = next((a for a in self.x_accounts if a.label() == self.x_account_var.get()), None)
        if account and account is not self.x_account:
            self._select_x_account(account)

    def _select_x_account(self, account: XAccount) -> None:
        """Saved token: refreshed in the background, no browser."""
        if self.worker and self.worker.is_alive():
            self._refresh_x_accounts()
            return
        self.x_account = account
        self.x_client = None
        self._refresh_x_accounts()
        if not self.x_on_var.get():
            self.x_status_var.set(f"@{account.username}: tick 'Đăng lên X' để kết nối")
            return
        self.x_status_var.set(f"Đang kết nối @{account.username}...")
        self._connecting.add("x")

        def run() -> None:
            try:
                client = XClient(self._log, account)
                client.connect()
            except Exception as exc:
                self.events.put(("x_error", (account, str(exc))))
                return
            self.events.put(("x_connected", (account, client)))

        threading.Thread(target=run, daemon=True).start()

    def _add_x_account(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        try:
            client = XClient(self._log)
        except RuntimeError as exc:
            messagebox.showinfo("Cài đặt X", str(exc), parent=self.window)
            self._x_settings()
            return
        self._save_settings()
        self.x_status_var.set("Đăng nhập X trên trình duyệt (chọn đúng tài khoản)...")
        self._run_worker(self._add_x_account_job, client)

    def _add_x_account_job(self, client: XClient) -> None:
        account = client.login(self.cancel_event)
        existing = next((a for a in self.x_accounts if a.user_id == account.user_id), None)
        if existing:
            existing.username, existing.name = account.username, account.name
            account = existing
        else:
            self.x_accounts.append(account)
        client.account = account
        x_upload.save_accounts(self.x_accounts)
        self.events.put(("x_connected", (account, client)))
        self.events.put(("idle", f"Đã thêm tài khoản X @{account.username}"))

    def _remove_x_account(self) -> None:
        if not self.x_account or (self.worker and self.worker.is_alive()):
            return
        if not messagebox.askyesno(
            "Xóa tài khoản X", f"Xóa \"{self.x_account.label()}\" khỏi danh sách (xóa luôn token)?", parent=self.window
        ):
            return
        x_upload.remove_account(self.x_account, self.x_accounts)
        self.x_account = None
        self.x_client = None
        self.x_status_var.set("Chưa chọn tài khoản X")
        self._refresh_x_accounts()
        if self.x_accounts:
            self._select_x_account(self.x_accounts[0])

    # ---------- TikTok (drafts) ----------
    def _build_tiktok_account(self, top: ttk.Frame) -> None:
        box = ttk.LabelFrame(
            top,
            labelwidget=ttk.Checkbutton(
                top, text="Đăng TikTok", variable=self.tiktok_on_var, command=self._on_platforms_changed
            ),
            padding=6,
        )
        box.grid(row=1, column=1, sticky="nsew", padx=(6, 0), pady=(6, 0))
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="Tài khoản").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.tiktok_combo = ttk.Combobox(box, textvariable=self.tiktok_account_var, state="readonly")
        self.tiktok_combo.grid(row=0, column=1, sticky="ew")
        self.tiktok_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_tiktok_account_selected())
        self.tiktok_login_button = ttk.Button(box, text="Thêm tài khoản TikTok...", command=self._add_tiktok_account)
        self.tiktok_login_button.grid(row=0, column=2, padx=(6, 0))
        ttk.Button(box, text="Xóa", command=self._remove_tiktok_account).grid(row=0, column=3, padx=(6, 0))
        setup = ttk.Frame(box)
        setup.grid(row=1, column=0, columnspan=4, sticky="w", pady=(4, 0))
        ttk.Button(setup, text="Dùng Zernio (không cần app TikTok)...", command=self._zernio_settings).pack(side="left")
        ttk.Button(setup, text="Cài đặt TikTok API + hướng dẫn...", command=self._tiktok_settings).pack(
            side="left", padx=(6, 0)
        )
        ttk.Label(box, textvariable=self.tiktok_status_var, font=("Segoe UI", 10, "bold")).grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(4, 0)
        )
        ttk.Label(
            box,
            text=f"[Zernio]: đăng thẳng lên TikTok với caption = title + hashtag (hoặc nội dung bài X), "
            f"tối đa 15 video / 24 giờ. TikTok API riêng: video vào hộp thư app thành bản nháp, "
            f"tối đa {TIKTOK_PENDING_LIMIT} draft chờ đăng / 24 giờ.",
            foreground="#666",
            wraplength=420,
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))

    def _build_fb_account(self, top: ttk.Frame) -> None:
        box = ttk.LabelFrame(
            top,
            labelwidget=ttk.Checkbutton(
                top, text="Đăng Facebook Fanpage (qua Zernio)", variable=self.fb_on_var, command=self._on_platforms_changed
            ),
            padding=6,
        )
        box.grid(row=2, column=1, sticky="nsew", padx=(6, 0), pady=(6, 0))
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="Fanpage").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.fb_combo = ttk.Combobox(box, textvariable=self.fb_page_var, state="readonly")
        self.fb_combo.grid(row=0, column=1, sticky="ew")
        ttk.Button(box, text="Tải fanpage", command=self._load_fb_pages).grid(row=0, column=2, padx=(6, 0))
        ttk.Label(box, text="Đăng dạng").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=(4, 0))
        ttk.Combobox(box, textvariable=self.fb_kind_var, values=list(FB_KIND_LABELS.values()), state="readonly").grid(
            row=1, column=1, columnspan=2, sticky="ew", pady=(4, 0)
        )
        ttk.Label(box, textvariable=self.fb_status_var, font=("Segoe UI", 10, "bold")).grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(4, 0)
        )
        ttk.Label(
            box,
            text="Caption = title + description. Theo lịch ở dưới, Zernio tự đăng đúng giờ. "
            "Reel: video dọc 3–90 giây, tối đa 30 Reel / 24 giờ mỗi trang. Kết nối Facebook trên zernio.com "
            "(dùng chung Zernio key với TikTok), rồi bấm 'Tải fanpage'.",
            foreground="#666",
            wraplength=420,
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))

    def _fb_page(self) -> facebook_zernio.FacebookPage | None:
        return next((p for p in self.fb_pages if p.label() == self.fb_page_var.get()), None)

    def _fill_fb_pages(self) -> None:
        labels = [p.label() for p in self.fb_pages]
        self.fb_combo.configure(values=labels)
        current = self._fb_page()
        wanted = current.key if current else self._saved_fb_page
        self.fb_page_var.set(next((p.label() for p in self.fb_pages if p.key == wanted), labels[0] if labels else ""))
        self.fb_status_var.set(
            f"{len(self.fb_pages)} fanpage qua Zernio" if self.fb_pages
            else "Chưa có fanpage: kết nối Facebook trên zernio.com rồi bấm 'Tải fanpage'"
        )

    def _load_fb_pages(self) -> None:
        key = str(zernio_upload.load_settings().get("api_key", "")).strip()
        if not key:
            key = (simpledialog.askstring("Zernio API key", "Dán Zernio API key (zernio.com → API keys):", parent=self.window) or "").strip()
            if not key:
                return
            zernio_upload.save_settings({**zernio_upload.load_settings(), "api_key": key})
        self.fb_status_var.set("Đang tải fanpage từ Zernio...")

        def work() -> None:
            try:
                pages = facebook_zernio.facebook_pages(zernio_upload.ZernioApi(key))
            except Exception as exc:  # noqa: BLE001
                self.events.put(("status", f"Facebook: {exc}"))
                self.window.after(0, lambda: self.fb_status_var.set("Lỗi tải fanpage (xem dòng trạng thái)"))
                return
            facebook_zernio.save_pages(pages)

            def done() -> None:
                self.fb_pages = pages
                self._fill_fb_pages()
                if not pages:
                    webbrowser.open("https://zernio.com/dashboard")
                    self.fb_status_var.set("Chưa có Facebook trên Zernio: Connect account → Facebook, chọn fanpage, rồi bấm lại")

            self.window.after(0, done)

        threading.Thread(target=work, daemon=True).start()

    def _fb_caption(self, item: UploadItem) -> str:
        return "\n\n".join(part for part in (item.title.strip(), item.description.strip()) if part)

    def _tiktok_settings(self) -> None:
        window = tk.Toplevel(self.window)
        window.title("Cài đặt TikTok")
        window.geometry("760x640")
        window.transient(self.window)
        frame = ttk.Frame(window, padding=10)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(0, weight=1)
        guide = scrolledtext.ScrolledText(frame, wrap="word", height=22)
        guide.grid(row=0, column=0, columnspan=3, sticky="nsew")
        guide.insert("1.0", i18n.translate(TIKTOK_GUIDE))
        guide.configure(state="disabled")
        client_key, client_secret = tiktok_upload.load_app()
        key_var = tk.StringVar(value=client_key)
        secret_var = tk.StringVar(value=client_secret)
        ttk.Label(frame, text="Client key").grid(row=1, column=0, sticky="w", pady=(8, 0), padx=(0, 6))
        ttk.Entry(frame, textvariable=key_var).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(frame, text="Client secret").grid(row=2, column=0, sticky="w", pady=(4, 0), padx=(0, 6))
        secret_entry = ttk.Entry(frame, textvariable=secret_var, show="*")
        secret_entry.grid(row=2, column=1, sticky="ew", pady=(4, 0))
        show = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame, text="Hiện", variable=show, command=lambda: secret_entry.configure(show="" if show.get() else "*")
        ).grid(row=2, column=2, padx=(6, 0), pady=(4, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Button(
            buttons, text="Mở developers.tiktok.com", command=lambda: webbrowser.open("https://developers.tiktok.com/apps/")
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="Copy Redirect URI",
            command=lambda: (window.clipboard_clear(), window.clipboard_append(tiktok_upload.REDIRECT_URI)),
        ).pack(side="left", padx=(6, 0))

        def save() -> None:
            if not key_var.get().strip() or not secret_var.get().strip():
                messagebox.showerror("Thiếu thông tin", "Dán đủ Client key và Client secret.", parent=window)
                return
            tiktok_upload.save_app(key_var.get(), secret_var.get())
            window.destroy()
            if not self.tiktok_accounts:
                self.tiktok_status_var.set("Đã lưu. Bấm 'Thêm tài khoản TikTok...' để đăng nhập.")

        ttk.Button(buttons, text="Lưu", command=save).pack(side="left", padx=(6, 0))

    def _zernio_settings(self) -> None:
        """API key of zernio.com + post mode; loads the TikTok accounts connected there."""
        settings = zernio_upload.load_settings()
        window = tk.Toplevel(self.window)
        window.title("TikTok qua Zernio")
        window.transient(self.window)
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        ttk.Label(
            frame,
            text="1. Tạo tài khoản zernio.com, kết nối TikTok trong dashboard (Connect account).\n"
            "2. Vào API keys, tạo key (dạng sk_...) rồi dán vào đây.\n"
            "3. Bấm 'Kết nối + tải tài khoản': các tài khoản TikTok hiện trong danh sách với tiền tố [Zernio].",
            justify="left",
        ).grid(row=0, column=0, columnspan=3, sticky="w")
        key_var = tk.StringVar(value=str(settings.get("api_key", "")))
        ttk.Label(frame, text="Zernio API key").grid(row=1, column=0, sticky="w", pady=(10, 0), padx=(0, 6))
        key_entry = ttk.Entry(frame, textvariable=key_var, show="*", width=60)
        key_entry.grid(row=1, column=1, sticky="ew", pady=(10, 0))
        show = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame, text="Hiện", variable=show, command=lambda: key_entry.configure(show="" if show.get() else "*")
        ).grid(row=1, column=2, padx=(6, 0), pady=(10, 0))
        mode_var = tk.StringVar(value=str(settings.get("mode") or zernio_upload.MODE_PUBLISH))
        ttk.Label(frame, text="Khi đăng").grid(row=2, column=0, sticky="nw", pady=(8, 0), padx=(0, 6))
        modes = ttk.Frame(frame)
        modes.grid(row=2, column=1, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Radiobutton(modes, text="Đăng công khai ngay", value=zernio_upload.MODE_PUBLISH, variable=mode_var).pack(anchor="w")
        ttk.Radiobutton(
            modes, text="Gửi vào hộp nháp app TikTok (tự đăng trong app; tối đa 5 nháp / 24 giờ)",
            value=zernio_upload.MODE_DRAFT, variable=mode_var,
        ).pack(anchor="w")
        status_var = tk.StringVar(value=f"Đã có {len(zernio_upload.load_accounts())} tài khoản TikTok qua Zernio.")
        ttk.Label(frame, textvariable=status_var, foreground="#555").grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Button(buttons, text="Mở Zernio API keys", command=lambda: webbrowser.open(zernio_upload.DASHBOARD_URL)).pack(side="left")

        def connect() -> None:
            key = key_var.get().strip()
            if not key:
                messagebox.showerror("Thiếu API key", "Dán Zernio API key trước.", parent=window)
                return
            status_var.set("Đang kết nối Zernio...")

            def run() -> None:
                try:
                    accounts = zernio_upload.ZernioApi(key).tiktok_accounts()
                except Exception as exc:
                    window.after(0, lambda: status_var.set(f"Lỗi: {exc}"))
                    return
                data = {**zernio_upload.load_settings(), "api_key": key, "mode": mode_var.get(),
                        "accounts": [{"id": a.account_id, "name": a.display_name} for a in accounts]}
                zernio_upload.save_settings(data)

                def done() -> None:
                    if not accounts:
                        status_var.set("Key đúng nhưng chưa có tài khoản TikTok nào kết nối trên Zernio.")
                        return
                    status_var.set(f"Đã tải {len(accounts)} tài khoản TikTok: " + ", ".join(a.display_name for a in accounts))
                    if not self.closed:
                        self._load_tiktok_accounts()

                window.after(0, done)

            threading.Thread(target=run, daemon=True).start()

        def save_mode() -> None:
            zernio_upload.save_settings({**zernio_upload.load_settings(), "api_key": key_var.get().strip(), "mode": mode_var.get()})
            # A connected Zernio client keeps its settings: reconnect so the new mode applies.
            if isinstance(self.tiktok_account, ZernioAccount):
                self._select_tiktok_account(self.tiktok_account)
            window.destroy()

        ttk.Button(buttons, text="Kết nối + tải tài khoản", command=connect).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Lưu + đóng", command=save_mode).pack(side="left", padx=(6, 0))

    def _load_tiktok_accounts(self) -> None:
        self.tiktok_accounts = [*tiktok_upload.load_accounts(), *zernio_upload.load_accounts()]
        self._refresh_tiktok_accounts()
        if not self.tiktok_accounts:
            client_key, _secret = tiktok_upload.load_app()
            self.tiktok_status_var.set(
                "Chưa có tài khoản TikTok: bấm 'Thêm tài khoản TikTok...'"
                if client_key
                else "Chưa cài đặt TikTok: bấm 'Dùng Zernio...' (dễ nhất) hoặc 'Cài đặt TikTok API...'"
            )
            return
        saved = next((a for a in self.tiktok_accounts if a.open_id == self._saved_tiktok_account), self.tiktok_accounts[0])
        self._select_tiktok_account(saved)

    def _refresh_tiktok_accounts(self) -> None:
        self.tiktok_combo.configure(values=[a.label() for a in self.tiktok_accounts])
        self.tiktok_account_var.set(self.tiktok_account.label() if self.tiktok_account in self.tiktok_accounts else "")

    def _on_tiktok_account_selected(self) -> None:
        account = next((a for a in self.tiktok_accounts if a.label() == self.tiktok_account_var.get()), None)
        if account and account is not self.tiktok_account:
            self._select_tiktok_account(account)
            # Zernio accounts take part in the batch schedule, the TikTok API ones do not.
            self._schedule_soon()

    def _select_tiktok_account(self, account: TikTokAccount) -> None:
        """Saved token: refreshed in the background, no browser."""
        if self.worker and self.worker.is_alive():
            self._refresh_tiktok_accounts()
            return
        self.tiktok_account = account
        self.tiktok_client = None
        self._refresh_tiktok_accounts()
        if not self.tiktok_on_var.get():
            self.tiktok_status_var.set(f"{account.display_name}: tick 'Gửi draft lên TikTok' để kết nối")
            return
        self.tiktok_status_var.set(f"Đang kết nối {account.display_name}...")
        self._connecting.add("tiktok")

        def run() -> None:
            try:
                client = (
                    ZernioTikTokClient(self._log, account) if isinstance(account, ZernioAccount)
                    else TikTokClient(self._log, account)
                )
                client.connect()
            except Exception as exc:
                self.events.put(("tiktok_error", (account, str(exc))))
                return
            self.events.put(("tiktok_connected", (account, client)))

        threading.Thread(target=run, daemon=True).start()

    def _add_tiktok_account(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        try:
            client = TikTokClient(self._log)
        except RuntimeError as exc:
            messagebox.showinfo("Cài đặt TikTok", str(exc), parent=self.window)
            self._tiktok_settings()
            return
        self._save_settings()
        self.tiktok_status_var.set("Đăng nhập TikTok trên trình duyệt (chọn đúng tài khoản)...")
        self._run_worker(self._add_tiktok_account_job, client)

    def _add_tiktok_account_job(self, client: TikTokClient) -> None:
        account = client.login(self.cancel_event)
        existing = next((a for a in self.tiktok_accounts if a.open_id == account.open_id), None)
        if existing:
            existing.display_name = account.display_name
            account = existing
        else:
            self.tiktok_accounts.append(account)
        client.account = account
        client._save_token()
        tiktok_upload.save_accounts(self.tiktok_accounts)
        self.events.put(("tiktok_connected", (account, client)))
        self.events.put(("idle", f"Đã thêm tài khoản TikTok {account.display_name}"))

    def _remove_tiktok_account(self) -> None:
        if not self.tiktok_account or (self.worker and self.worker.is_alive()):
            return
        if not messagebox.askyesno(
            "Xóa tài khoản TikTok",
            f"Xóa \"{self.tiktok_account.label()}\" khỏi danh sách (xóa luôn token)?",
            parent=self.window,
        ):
            return
        if isinstance(self.tiktok_account, ZernioAccount):
            # Only forgotten by the tool; it stays connected on zernio.com.
            settings = zernio_upload.load_settings()
            settings["accounts"] = [
                item for item in settings.get("accounts", [])
                if not (isinstance(item, dict) and item.get("id") == self.tiktok_account.account_id)
            ]
            zernio_upload.save_settings(settings)
            self.tiktok_accounts.remove(self.tiktok_account)
        else:
            tiktok_upload.remove_account(self.tiktok_account, self.tiktok_accounts)
        self.tiktok_account = None
        self.tiktok_client = None
        self.tiktok_status_var.set("Chưa chọn tài khoản TikTok")
        self._refresh_tiktok_accounts()
        if self.tiktok_accounts:
            self._select_tiktok_account(self.tiktok_accounts[0])

    def _x_limit(self) -> int:
        return PREMIUM_TEXT_LIMIT if self.x_premium_var.get() else TEXT_LIMIT

    def _x_text(self, item: UploadItem) -> str:
        return item.x_text or default_post_text(item.title, item.description, self._x_limit())

    def _update_x_count(self) -> None:
        length = weighted_length(self.x_text.get("1.0", "end-1c"))
        self.x_count_var.set(f"{length}/{self._x_limit()}" + (" (quá dài)" if length > self._x_limit() else ""))

    def _pending(self, item: UploadItem) -> bool:
        """Still has a chosen platform where this video is not posted yet."""
        return (
            (self.youtube_on_var.get() and not item.video_id)
            or (self.x_on_var.get() and not item.x_post_id)
            or (self.tiktok_on_var.get() and not item.tiktok_publish_id)
            or (self.fb_on_var.get() and not item.fb_post_id)
        )

    def _on_platforms_changed(self) -> None:
        self._update_count()
        self._schedule_soon()
        # A platform just ticked: connect its chosen account now.
        if self.youtube_on_var.get() and self.account and self.uploader is None and "youtube" not in self._connecting:
            self._select_account(self.account)
        if self.x_on_var.get() and self.x_account and self.x_client is None and "x" not in self._connecting:
            self._select_x_account(self.x_account)
        if (
            self.tiktok_on_var.get() and self.tiktok_account and self.tiktok_client is None
            and "tiktok" not in self._connecting
        ):
            self._select_tiktok_account(self.tiktok_account)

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

    def _zernio_tiktok(self) -> bool:
        """TikTok ticked with a Zernio account: posts can be scheduled like YouTube."""
        return bool(self.tiktok_on_var.get()) and isinstance(self.tiktok_account, ZernioAccount)

    def _zernio_scheduled(self) -> bool:
        """A platform Zernio posts on time is ticked (TikTok via Zernio, Facebook)."""
        return self._zernio_tiktok() or bool(self.fb_on_var.get())

    def _zernio_missing(self, item: UploadItem) -> bool:
        return (self._zernio_tiktok() and not item.tiktok_publish_id) or (bool(self.fb_on_var.get()) and not item.fb_post_id)

    def _recompute_schedule(self) -> None:
        """Give every ticked video the next slot, in list order."""
        self._schedule_job = None
        if self.youtube_on_var.get() or not self._zernio_scheduled():
            ticked = [
                iid for iid in self.tree.get_children() if self.items[iid].selected and not self.items[iid].video_id
            ]
        else:
            # Zernio platforms only: every ticked video not yet sent there gets a slot.
            ticked = [
                iid for iid in self.tree.get_children()
                if self.items[iid].selected and self._zernio_missing(self.items[iid])
            ]
        for iid, item in self.items.items():
            if not item.video_id or iid in ticked:
                item.publish_at = ""
        self.schedule_error = ""
        if self.schedule_on_var.get() and (self.youtube_on_var.get() or self._zernio_scheduled()) and ticked:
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
                CHECK if item.selected else UNCHECK,
                item.path.name,
                item.title,
                schedule,
                size_text(item.path),
                item.status,
                item.x_status,
                item.tiktok_status,
                item.fb_status,
            ),
        )

    def _update_count(self) -> None:
        count = sum(1 for item in self.items.values() if item.selected and self._pending(item))
        self.upload_button.configure(text=f"Upload {count} video đã tick")

    def _toggle(self, iids: Sequence[str]) -> None:
        if self.worker and self.worker.is_alive():
            return
        ticking = [iid for iid in iids if not self.items[iid].selected]
        allowed = set(self._allow_repost(ticking))
        for iid in iids:
            item = self.items[iid]
            item.selected = not item.selected and iid in allowed
            self._refresh(iid)
        self._update_count()
        self._recompute_schedule()

    def _set_all(self, value: bool) -> None:
        if self.worker and self.worker.is_alive():
            return
        allowed = set(self._allow_repost([iid for iid, item in self.items.items() if not item.selected])) if value else set()
        for iid, item in self.items.items():
            item.selected = value and (item.selected or iid in allowed)
            self._refresh(iid)
        self._update_count()
        self._recompute_schedule()

    def _posted_on(self, item: UploadItem) -> list[str]:
        """Chosen platforms where this video is already posted."""
        return [
            name
            for name, on, posted in (
                ("YouTube", self.youtube_on_var.get(), item.video_id),
                ("X", self.x_on_var.get(), item.x_post_id),
                ("TikTok", self.tiktok_on_var.get(), item.tiktok_publish_id),
                ("Facebook", self.fb_on_var.get(), item.fb_post_id),
            )
            if on and posted
        ]

    def _allow_repost(self, iids: Sequence[str]) -> list[str]:
        """Videos being ticked that are already posted (e.g. deleted on YouTube afterwards):
        ask once; yes forgets the old post so they go up again, no skips what is done."""
        done = [iid for iid in iids if self._posted_on(self.items[iid])]
        if not done:
            return list(iids)
        names = "\n".join(
            f"- {self.items[iid].path.name} ({', '.join(self._posted_on(self.items[iid]))})" for iid in done[:8]
        )
        more = f"\n... và {len(done) - 8} video khác" if len(done) > 8 else ""
        if not messagebox.askyesno(
            "Video đã đăng trước đó",
            f"{len(done)} video đã đăng trước đó:\n{names}{more}\n\n"
            "Đăng lại (vd đã xóa video/bài trên kia)?\n"
            "Không = giữ bài cũ, chỉ đăng nền tảng còn thiếu.",
            parent=self.window,
        ):
            return [iid for iid in iids if self._pending(self.items[iid])]
        for iid in done:
            item = self.items[iid]
            if self.youtube_on_var.get() and item.video_id:
                item.video_id = ""
                item.publish_at = ""
                item.status = "Sẽ up lại"
            if self.x_on_var.get() and item.x_post_id:
                item.x_post_id = ""
                item.x_status = "Sẽ đăng lại"
            if self.tiktok_on_var.get() and item.tiktok_publish_id:
                item.tiktok_publish_id = ""
                item.tiktok_status = "Sẽ gửi lại"
            if self.fb_on_var.get() and item.fb_post_id:
                item.fb_post_id = ""
                item.fb_status = "Sẽ đăng lại"
        return list(iids)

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
        self.x_text.delete("1.0", "end")
        self.x_text.insert("1.0", self._x_text(item) if item else "")
        self._update_x_count()
        self.prompt_text.delete("1.0", "end")
        self.prompt_text.insert("1.0", item.thumbnail_prompt if item else "")
        self._show_preview(item.thumbnail if item else None)
        self.current = selection[0] if selection else None
        self._update_title_count()

    def _commit(self) -> None:
        if self.current is None:
            return
        item = self.items[self.current]
        x_text = self.x_text.get("1.0", "end-1c").strip()
        # Left as generated: keeps following the title/hashtags (stored empty).
        follows = x_text == self._x_text(item) and not item.x_text
        item.title = self.title_var.get()
        item.tags = [tag.strip() for tag in self.tags_var.get().split(",") if tag.strip()]
        item.description = self.desc_text.get("1.0", "end-1c")
        item.thumbnail_prompt = self.prompt_text.get("1.0", "end-1c").strip()
        if follows:
            generated = self._x_text(item)
            if generated != x_text:
                self.x_text.delete("1.0", "end")
                self.x_text.insert("1.0", generated)
        else:
            item.x_text = x_text
        self._update_x_count()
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
            self._show_preview(Path(path))

    def _clear_thumb(self) -> None:
        if self.current is not None:
            self.items[self.current].thumbnail = None
            self.thumb_var.set("")
            self._show_preview(None)

    # ---------- bulk export (BULK_METADATA_FORMAT.md) ----------
    def _export(self, mode: str) -> None:
        children = list(self.tree.get_children())
        iids = [iid for iid in children if self.items[iid].selected] or children
        language = self._language()
        records = [
            video_record(
                item.path.name,
                item.title,
                item.description,
                item.tags,
                self._x_text(item),
                language,
                item.thumbnail.name if item.thumbnail else "",
            )
            for item in (self.items[iid] for iid in iids)
        ]
        if mode == "file":
            path = filedialog.asksaveasfilename(
                parent=self.window,
                title="Lưu title/description",
                defaultextension=".json",
                initialfile="videos_metadata.json",
                filetypes=(("JSON", "*.json"), ("Text", "*.txt")),
            )
            if not path:
                return
            content = to_text(records) if path.lower().endswith(".txt") else to_json(records)
            Path(path).write_text(content, encoding="utf-8")
            self.status_var.set(f"Đã lưu {len(records)} video vào {path}")
            return
        self.window.clipboard_clear()
        self.window.clipboard_append(to_json(records) if mode == "json" else to_text(records))
        self.status_var.set(f"Đã copy {len(records)} video ({'JSON' if mode == 'json' else 'text'}).")

    # ---------- AI thumbnail ----------
    def _start_thumbnails(self, current: bool) -> None:
        if self.worker and self.worker.is_alive():
            return
        if current:
            jobs = [self.current] if self.current is not None else []
        else:
            jobs = [
                iid for iid in self.tree.get_children() if self.items[iid].selected and not self.items[iid].thumbnail
            ]
        label = self.thumb_model_var.get()
        key = (self.fal_key_var if provider_of(label) == "fal" else self.gemini_key_var).get()
        try:
            if not jobs:
                raise ValueError("Chọn một video." if current else "Không có video đã tick nào thiếu thumbnail.")
            generator = ThumbnailGenerator(label, key, self._log, self.cancel_event)
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("Chưa tạo được thumbnail", str(exc), parent=self.window)
            return
        self._save_settings()
        for iid in jobs:
            self.items[iid].status = "Chờ tạo thumbnail..."
            self._refresh(iid)
        self._run_worker(self._thumbnail_job, jobs, generator, self._thumb_workers())

    def _thumb_workers(self) -> int:
        try:
            return max(1, min(MAX_THUMB_WORKERS, int(self.thumb_workers_var.get())))
        except (ValueError, tk.TclError):
            return DEFAULT_THUMB_WORKERS

    def _thumbnail_job(self, jobs: list[str], generator: ThumbnailGenerator, workers: int) -> None:
        """Several images at once (each request takes 10-60 s); results arrive in any order."""

        def one(iid: str) -> bool:
            if self.cancel_event.is_set():
                self.events.put(("row", (iid, {"status": "Đã dừng"})))
                raise InterruptedError("Stopped by user.")
            item = self.items[iid]
            self.events.put(("row", (iid, {"status": "Đang tạo thumbnail..."})))
            self._log(f"Tạo thumbnail {item.path.name}...")
            try:
                path = generator.generate(
                    item.thumbnail_prompt or fallback_prompt(item.title),
                    thumbnail_path(item.path),
                    is_vertical(item.path),
                )
            except InterruptedError:
                self.events.put(("row", (iid, {"status": "Đã dừng"})))
                raise
            except Exception as exc:
                traceback.print_exc()
                self.events.put(("row", (iid, {"status": f"Lỗi thumbnail: {exc}"})))
                return False
            self.events.put(("row", (iid, {"status": "Đã tạo thumbnail", "thumbnail": path})))
            return True

        done = failed = 0
        self.events.put(("progress", 0))
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as pool:
            futures = [pool.submit(one, iid) for iid in jobs]
            for finished, future in enumerate(as_completed(futures), start=1):
                try:
                    if future.result():
                        done += 1
                    else:
                        failed += 1
                except InterruptedError:
                    continue
                self.events.put(("progress", finished / len(jobs) * 100))
        if self.cancel_event.is_set():
            raise InterruptedError("Stopped by user.")
        self.events.put(("idle", f"Tạo xong {done} thumbnail" + (f", {failed} lỗi." if failed else ".")))

    def _start_thumbnail_reupload(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        jobs = [iid for iid in self.tree.get_children() if self.items[iid].selected]
        if not self.uploader or not self.account:
            messagebox.showerror("Chưa kết nối YouTube", "Chọn kênh YouTube và chờ kết nối xong.", parent=self.window)
            return
        jobs = [iid for iid in jobs if self.items[iid].video_id]
        if not jobs:
            messagebox.showerror("Chưa chọn video đã đăng", "Tick các video đã upload để tải lại thumbnail.", parent=self.window)
            return
        label = self.thumb_model_var.get()
        key = (self.fal_key_var if provider_of(label) == "fal" else self.gemini_key_var).get()
        try:
            generator = ThumbnailGenerator(label, key, self._log, self.cancel_event)
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("Chưa tạo được thumbnail", str(exc), parent=self.window)
            return
        history = load_history()
        mismatched = [
            self.items[iid].title for iid in jobs
            if (history.get(file_key(self.items[iid].path), {}).get("channel_id")
                and history[file_key(self.items[iid].path)]["channel_id"] != self.account.channel_id)
        ]
        if mismatched:
            messagebox.showerror(
                "Sai kênh", "Các video sau thuộc kênh khác với kênh đang chọn:\n" + "\n".join(mismatched),
                parent=self.window,
            )
            return
        self._save_settings()
        for iid in jobs:
            self.items[iid].status = "Chờ tạo và tải thumbnail..."
            self._refresh(iid)
        self._run_worker(self._thumbnail_reupload_job, jobs, generator, self.uploader)

    def _thumbnail_reupload_job(
        self, jobs: list[str], generator: ThumbnailGenerator, uploader: YouTubeUploader
    ) -> None:
        done = failed = 0
        for index, iid in enumerate(jobs, start=1):
            if self.cancel_event.is_set():
                raise InterruptedError("Stopped by user.")
            item = self.items[iid]
            self.events.put(("row", (iid, {"status": "Đang tạo thumbnail..."})))
            try:
                title, description = uploader.video_metadata(item.video_id)
                title = title or item.title
                description = description or item.description
                prompt = item.thumbnail_prompt or fallback_prompt(title, description)
                self.events.put(("row", (iid, {
                    "title": title, "description": description, "thumbnail_prompt": prompt
                })))
                path = generator.generate(prompt, thumbnail_path(item.path), is_vertical(item.path))
                self.events.put(("row", (iid, {"thumbnail": path, "status": "Đang chờ YouTube xử lý video..."})))
                uploader.set_thumbnail(item.video_id, path, wait_for_processing=True, cancel_event=self.cancel_event)
            except InterruptedError:
                raise
            except Exception as exc:
                failed += 1
                self.events.put(("row", (iid, {"status": f"Lỗi thumbnail: {exc}"})))
            else:
                done += 1
                self.events.put(("row", (iid, {"status": f"Đã tải lại thumbnail: {item.video_id}"})))
            self.events.put(("progress", index / len(jobs) * 100))
        self.events.put(("idle", f"Tải lại xong {done} thumbnail" + (f", {failed} lỗi." if failed else ".")))

    def _show_channel_videos(
        self, account: Account, uploader: YouTubeUploader, videos: list[dict[str, Any]]
    ) -> None:
        dialog = tk.Toplevel(self.window)
        dialog.title(f"Video trên kênh: {account.channel}")
        dialog.geometry("900x620")
        dialog.transient(self.window)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1)
        ttk.Style(dialog).configure("ChannelVideo.Treeview", rowheight=66)
        ttk.Label(
            dialog,
            text=f"Tìm thấy {len(videos)} video. Chọn video cần tạo và tải lại thumbnail.",
        ).grid(row=0, column=0, sticky="w", padx=10, pady=8)
        columns = ("title", "date", "state", "id")
        tree = ttk.Treeview(
            dialog, columns=columns, show="tree headings", selectmode="extended", style="ChannelVideo.Treeview"
        )
        tree.heading("#0", text="Thumbnail")
        tree.column("#0", width=104, minwidth=104, stretch=False, anchor="center")
        tree.heading("title", text="Title")
        tree.heading("date", text="Ngày đăng / lịch")
        tree.heading("state", text="Trạng thái")
        tree.heading("id", text="Video ID")
        tree.column("title", width=560, stretch=True)
        tree.column("date", width=150, stretch=False)
        tree.column("state", width=110, stretch=False)
        tree.column("id", width=170, stretch=False)
        tree.grid(row=1, column=0, sticky="nsew", padx=(10, 0), pady=(0, 8))
        scrollbar = ttk.Scrollbar(dialog, orient="vertical", command=tree.yview)
        scrollbar.grid(row=1, column=1, sticky="ns", padx=(0, 10), pady=(0, 8))
        tree.configure(yscrollcommand=scrollbar.set)
        self.channel_preview_images = []
        for index, video in enumerate(videos):
            photo = None
            try:
                if video.get("preview_bytes"):
                    from PIL import Image, ImageTk

                    image = Image.open(io.BytesIO(video["preview_bytes"])).convert("RGB")
                    image.thumbnail((96, 54))
                    photo = ImageTk.PhotoImage(image, master=dialog)
                    self.channel_preview_images.append(photo)
            except Exception:
                photo = None
            tree.insert(
                "", "end", iid=str(index), image=photo,
                values=(
                    video["title"],
                    str(video.get("published_at", ""))[:16].replace("T", " "),
                    "ĐÃ LÊN LỊCH" if video.get("scheduled") else video.get("privacy_status", ""),
                    video["video_id"],
                ),
            )
        buttons = ttk.Frame(dialog)
        buttons.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 10))
        ttk.Button(buttons, text="Chọn tất cả", command=lambda: tree.selection_set(tree.get_children())).pack(side="left")
        ttk.Button(buttons, text="Đóng", command=dialog.destroy).pack(side="right")
        ttk.Button(
            buttons, text="Tạo + tải lại thumbnail đã chọn",
            command=lambda: self._start_remote_thumbnail_jobs(dialog, tree, videos, account, uploader),
        ).pack(side="right", padx=(0, 8))

    def _start_remote_thumbnail_jobs(
        self,
        dialog: tk.Toplevel,
        tree: ttk.Treeview,
        videos: list[dict[str, Any]],
        account: Account,
        uploader: YouTubeUploader,
    ) -> None:
        indexes = tree.selection()
        if not indexes:
            messagebox.showinfo("Chưa chọn video", "Chọn ít nhất một video trong danh sách.", parent=dialog)
            return
        label = self.thumb_model_var.get()
        key = (self.fal_key_var if provider_of(label) == "fal" else self.gemini_key_var).get()
        try:
            generator = ThumbnailGenerator(label, key, self._log, self.cancel_event)
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("Chưa tạo được thumbnail", str(exc), parent=dialog)
            return
        selected = [videos[int(index)] for index in indexes]
        dialog.destroy()
        self._save_settings()
        self._run_worker(self._remote_thumbnail_job, selected, generator, account, uploader)

    def _remote_thumbnail_job(
        self,
        videos: list[dict[str, Any]],
        generator: ThumbnailGenerator,
        account: Account,
        uploader: YouTubeUploader,
    ) -> None:
        output_dir = Path(tempfile.gettempdir()) / "VideoAI" / "youtube_thumbnails" / account.channel_id
        output_dir.mkdir(parents=True, exist_ok=True)
        done = failed = 0
        for index, video in enumerate(videos, start=1):
            if self.cancel_event.is_set():
                raise InterruptedError("Stopped by user.")
            video_id = str(video["video_id"])
            self._log(f"Tạo thumbnail {index}/{len(videos)}: {video.get('title', video_id)}")
            try:
                prompt = fallback_prompt(str(video.get("title", "")), str(video.get("description", "")))
                path = generator.generate(
                    prompt,
                    output_dir / f"{video_id}_thumbnail.jpg",
                    bool(video.get("vertical", False)),
                )
                uploader.set_thumbnail(video_id, path, wait_for_processing=True, cancel_event=self.cancel_event)
            except InterruptedError:
                raise
            except Exception as exc:
                failed += 1
                self._log(f"Lỗi thumbnail {video_id}: {exc}")
            else:
                done += 1
                self._log(f"Đã tải lại thumbnail: {video.get('title', video_id)}")
            self.events.put(("progress", index / len(videos) * 100))
        self.events.put((
            "idle",
            f"Kênh {account.channel}: tải lại xong {done} thumbnail"
            + (f", {failed} lỗi." if failed else "."),
        ))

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
        if item and item.x_post_id and self.tree.identify_column(event.x) == "#7":
            webbrowser.open(x_upload.post_url(item.x_post_id))
        elif item and item.video_id:
            webbrowser.open(studio_url(item.video_id))

    # ---------- upload ----------
    def _options(self) -> UploadOptions:
        return UploadOptions(
            privacy=self._key(PRIVACY, self.privacy_var.get(), "private"),
            category_id=self._key(CATEGORIES, self.category_var.get(), "22"),
            made_for_kids=self.kids_var.get(),
            notify_subscribers=self.notify_var.get(),
            playlist_id=self.playlist_ids.get(self.playlist_var.get(), ""),
            language=self._language(),
        )

    def _language(self) -> str:
        """Code of the picked language; a typed code ("vi", "pt-PT"...) is used as is."""
        text = self.language_var.get().strip()
        return self._key(VIDEO_LANGUAGES, text, text)

    def _start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        jobs = [iid for iid in self.tree.get_children() if self.items[iid].selected]
        # A platform where the video is already posted is skipped (no duplicates).
        youtube = [iid for iid in jobs if self.youtube_on_var.get() and not self.items[iid].video_id]
        x_jobs = [iid for iid in jobs if self.x_on_var.get() and not self.items[iid].x_post_id]
        tiktok_jobs = [iid for iid in jobs if self.tiktok_on_var.get() and not self.items[iid].tiktok_publish_id]
        fb_jobs = [iid for iid in jobs if self.fb_on_var.get() and not self.items[iid].fb_post_id]
        try:
            if not (self.youtube_on_var.get() or self.x_on_var.get() or self.tiktok_on_var.get() or self.fb_on_var.get()):
                raise ValueError("Tick ít nhất một nền tảng: YouTube, X, TikTok hoặc Facebook.")
            if not jobs:
                raise ValueError("Chưa tick video nào.")
            if fb_jobs and self._fb_page() is None:
                raise ValueError("Chọn fanpage Facebook (bấm 'Tải fanpage' trong khung Facebook).")
            if not (youtube or x_jobs or tiktok_jobs or fb_jobs):
                raise ValueError("Các video đã tick đều đã đăng trên nền tảng đã chọn.")
            if youtube and (self.uploader is None or self.uploader.service is None):
                raise ValueError("Chọn tài khoản (hoặc Thêm tài khoản...) và chờ kết nối xong.")
            if x_jobs and self.x_client is None:
                raise ValueError("Chọn tài khoản X (hoặc Thêm tài khoản X...) và chờ kết nối xong.")
            if tiktok_jobs and self.tiktok_client is None:
                raise ValueError("Chọn tài khoản TikTok (hoặc Thêm tài khoản TikTok...) và chờ kết nối xong.")
            missing = [self.items[iid].path.name for iid in jobs if not self.items[iid].path.is_file()]
            if missing:
                raise ValueError("Không tìm thấy file:\n" + "\n".join(missing))
            no_title = [self.items[iid].path.name for iid in youtube if not self.items[iid].title.strip()]
            if no_title:
                raise ValueError("Các video sau chưa có title:\n" + "\n".join(no_title))
            too_long = [
                self.items[iid].path.name
                for iid in x_jobs
                if weighted_length(self._x_text(self.items[iid])) > self._x_limit()
            ]
            if too_long:
                raise ValueError(f"Bài X dài quá {self._x_limit()} ký tự:\n" + "\n".join(too_long))
            options = self._options()
            # Slots are taken again now, so none of them has slipped into the past.
            self._recompute_schedule()
            if (youtube or (tiktok_jobs and self._zernio_tiktok()) or fb_jobs) and self.schedule_on_var.get() and self.schedule_error:
                raise ValueError(self.schedule_error)
        except ValueError as exc:
            messagebox.showerror("Chưa upload được", str(exc), parent=self.window)
            return
        self._save_settings()
        english = i18n.english()
        summary = ""
        if youtube:
            privacy = PRIVACY[options.privacy]
            scheduled = [self.items[iid] for iid in youtube if self.items[iid].publish_at]
            when = ""
            if scheduled:
                privacy = PRIVACY["private"]
                first = describe(datetime.fromisoformat(scheduled[0].publish_at), english)
                last = describe(datetime.fromisoformat(scheduled[-1].publish_at), english)
                when = f"\nLên lịch công khai: {first} → {last} ({self.tz_var.get()})"
            playlist = f"\nThêm vào playlist: {self.playlist_var.get()}" if options.playlist_id else ""
            channel = self.account.label() if self.account else self.uploader.channel_title
            summary += f"YouTube: {len(youtube)} video lên kênh \"{channel}\"\nChế độ: {privacy}{when}{playlist}\n"
        if x_jobs:
            assert self.x_client is not None
            summary += f"X: {len(x_jobs)} bài lên @{self.x_client.username} (đăng ngay, X không hẹn giờ)\n"
        if tiktok_jobs and isinstance(self.tiktok_client, ZernioTikTokClient):
            draft_mode = self.tiktok_client.mode == zernio_upload.MODE_DRAFT
            planned = (
                [self.items[iid] for iid in tiktok_jobs if self.items[iid].publish_at]
                if self.schedule_on_var.get() and not draft_mode else []
            )
            if draft_mode:
                how = (
                    "gửi NGAY vào hộp nháp app TikTok (không theo lịch: hẹn giờ trong app khi đăng); "
                    "tối đa 5 nháp chờ / 24 giờ"
                )
            elif planned:
                first = describe(datetime.fromisoformat(planned[0].publish_at), english)
                last = describe(datetime.fromisoformat(planned[-1].publish_at), english)
                how = f"lên lịch {first} → {last} ({self.tz_var.get()}); Zernio tự đăng đúng giờ, tắt máy cũng được"
            else:
                how = self.tiktok_client.describe()
            summary += f"TikTok qua Zernio: {len(tiktok_jobs)} video lên {self.tiktok_client.display_name}, {how}\n"
            if len(tiktok_jobs) > 15 and not planned:
                summary += "  Lưu ý: TikTok cho tối đa 15 video / 24 giờ; phần vượt được Zernio giữ lại và tự đăng sau.\n"
        elif tiktok_jobs:
            assert self.tiktok_client is not None
            summary += f"TikTok: {len(tiktok_jobs)} draft vào hộp thư của {self.tiktok_client.display_name}\n"
            open_id = self.tiktok_client.account.open_id if self.tiktok_client.account else ""
            room = TIKTOK_PENDING_LIMIT - tiktok_upload.sent_last_day(open_id)
            if len(tiktok_jobs) > room:
                summary += (
                    f"  Lưu ý: TikTok chỉ cho {TIKTOK_PENDING_LIMIT} draft chờ đăng / 24 giờ "
                    f"(tool đã gửi {TIKTOK_PENDING_LIMIT - max(room, 0)} trong 24 giờ qua). "
                    "Phần vượt có thể bị từ chối: đăng/xóa bớt draft trong app rồi gửi tiếp.\n"
                )

        if fb_jobs:
            page = self._fb_page()
            assert page is not None
            planned = [self.items[iid] for iid in fb_jobs if self.items[iid].publish_at] if self.schedule_on_var.get() else []
            if planned:
                first = describe(datetime.fromisoformat(planned[0].publish_at), english)
                last = describe(datetime.fromisoformat(planned[-1].publish_at), english)
                how = f"lên lịch {first} → {last} ({self.tz_var.get()}); Zernio tự đăng đúng giờ, tắt máy cũng được"
            else:
                how = "đăng ngay"
            kind = self.fb_kind_var.get()
            summary += f"Facebook: {len(fb_jobs)} video lên trang \"{page.label()}\" ({kind}), {how}\n"
            reels = len(fb_jobs) if self._key(FB_KIND_LABELS, kind, FB_KIND_AUTO) != FB_KIND_FEED else 0
            if reels > 30 and not planned:
                summary += "  Lưu ý: Facebook cho tối đa 30 Reel / 24 giờ mỗi trang.\n"

        def line(item: UploadItem) -> str:
            slot = describe(datetime.fromisoformat(item.publish_at), english) + " — " if item.publish_at else ""
            return f"  • {slot}{item.title[:60]}"

        lines = "\n".join(line(self.items[iid]) for iid in jobs[:12])
        more = f"\n  ... và {len(jobs) - 12} video nữa" if len(jobs) > 12 else ""
        if not messagebox.askyesno("Xác nhận upload", f"{summary}\n{lines}{more}\n\nTiếp tục?", parent=self.window):
            return
        for iid in youtube:
            self.items[iid].status = "Đang chờ..."
        for iid in x_jobs:
            self.items[iid].x_status = "Đang chờ..."
            # The exact text is fixed now (the worker must not read Tk widgets).
            self.items[iid].x_text = self._x_text(self.items[iid])
        # TikTok caption and time (Zernio) are fixed now too: the worker must not read Tk variables.
        # Drafts go to the TikTok app inbox right away; the creator picks the time in the app.
        schedule_on = self.schedule_on_var.get() and not (
            isinstance(self.tiktok_client, ZernioTikTokClient) and self.tiktok_client.mode == zernio_upload.MODE_DRAFT
        )
        self._tiktok_plan = {
            iid: (self._x_text(self.items[iid]), self.items[iid].publish_at if schedule_on else "")
            for iid in tiktok_jobs
        }
        for iid in tiktok_jobs:
            self.items[iid].tiktok_status = "Đang chờ..."
        self._fb_plan = {
            iid: (self._fb_caption(self.items[iid]), self.items[iid].publish_at if self.schedule_on_var.get() else "")
            for iid in fb_jobs
        }
        self._fb_run_page = self._fb_page()
        self._fb_run_kind = self._key(FB_KIND_LABELS, self.fb_kind_var.get(), FB_KIND_AUTO)
        for iid in fb_jobs:
            self.items[iid].fb_status = "Đang chờ..."
        for iid in jobs:
            self._refresh(iid)
        self._run_worker(self._upload_job, jobs, options, set(youtube), set(x_jobs), set(tiktok_jobs), set(fb_jobs))

    def _upload_job(
        self, jobs: list[str], options: UploadOptions, youtube: set[str], x_jobs: set[str], tiktok_jobs: set[str],
        fb_jobs: set[str] | None = None,
    ) -> None:
        fb_jobs = fb_jobs or set()
        done = failed = 0
        steps = len(youtube) + len(x_jobs) + len(tiktok_jobs) + len(fb_jobs)
        step = 0
        youtube_stopped = ""
        tiktok_stopped = ""
        fb_stopped = ""
        fb_api = None
        if fb_jobs:
            try:
                fb_api = zernio_upload.ZernioApi(str(zernio_upload.load_settings().get("api_key", "")), self._log)
            except zernio_upload.ZernioStop as exc:
                fb_stopped = str(exc)
        tried_projects = {self.client.client_id} if self.client else set()
        for iid in jobs:
            if self.cancel_event.is_set():
                raise InterruptedError("Stopped by user.")
            item = self.items[iid]
            ok = True
            if iid in youtube:
                step += 1
                if youtube_stopped:
                    ok = False
                    self.events.put(("row", (iid, {"status": f"Bỏ qua: {youtube_stopped}"})))
                else:
                    error = self._upload_youtube(iid, item, options, step, steps)
                    if error is not None and "quota" in error.lower() and self._next_project(tried_projects):
                        error = self._upload_youtube(iid, item, options, step, steps)
                    if error is None:
                        done += 1
                    else:
                        ok = False
                        failed += 1
                        if "quota" in error.lower():
                            # Every following YouTube upload would fail the same way; X goes on.
                            youtube_stopped = error
            if iid in x_jobs:
                step += 1
                if self._post_x(iid, item, step, steps):
                    done += 1
                else:
                    ok = False
                    failed += 1
            if iid in tiktok_jobs:
                step += 1
                if tiktok_stopped:
                    ok = False
                    self.events.put(("row", (iid, {"tiktok_status": f"Bỏ qua: {tiktok_stopped}"})))
                else:
                    try:
                        sent = self._post_tiktok(iid, item, step, steps)
                    except TikTokLimitError as exc:
                        # Pending limit / token: the next drafts would fail the same way; the rest goes on.
                        sent = False
                        tiktok_stopped = str(exc).splitlines()[-1]
                    if sent:
                        done += 1
                    else:
                        ok = False
                        failed += 1
            if iid in fb_jobs:
                step += 1
                if fb_stopped or fb_api is None:
                    ok = False
                    self.events.put(("row", (iid, {"fb_status": f"Bỏ qua: {fb_stopped}"})))
                else:
                    try:
                        sent = self._post_facebook(fb_api, iid, item, step, steps)
                    except zernio_upload.ZernioStop as exc:
                        sent = False
                        fb_stopped = str(exc).splitlines()[-1]
                        self.events.put(("row", (iid, {"fb_status": f"Lỗi: {fb_stopped}"})))
                    if sent:
                        done += 1
                    else:
                        ok = False
                        failed += 1
            if ok:
                self.events.put(("row", (iid, {"selected": False})))
        self.events.put(("idle", f"Upload xong {done} video" + (f", {failed} lỗi." if failed else ".")))

    def _upload_youtube(self, iid: str, item: UploadItem, options: UploadOptions, step: int, steps: int) -> str | None:
        """Returns None when done, else the error text."""
        assert self.uploader is not None

        def progress(value: float) -> None:
            self.events.put(("row", (iid, {"status": f"Đang up {value * 100:.0f}%"})))
            self.events.put(("progress", ((step - 1) + value) / steps * 100))

        self._log(f"[{step}/{steps}] Đang upload {item.path.name}...")
        try:
            video_id, warnings = self.uploader.upload(item, options, progress, self.cancel_event)
        except InterruptedError:
            self.events.put(("row", (iid, {"status": "Đã dừng"})))
            raise
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("row", (iid, {"status": f"Lỗi: {exc}"})))
            return str(exc)
        remember_upload(
            item.path,
            video_id,
            item.title,
            self.uploader.channel_title,
            self.uploader.channel_id,
            item.publish_at,
            OAuthClient(str(self.uploader.client_secret)).client_id,
        )
        note = f" ({'; '.join(warnings)})" if warnings else ""
        self.events.put(("row", (iid, {"status": f"Xong: {video_id}{note}", "video_id": video_id})))
        return None

    def _post_x(self, iid: str, item: UploadItem, step: int, steps: int) -> bool:
        assert self.x_client is not None

        def progress(value: float) -> None:
            self.events.put(("row", (iid, {"x_status": f"Đang up {value * 100:.0f}%"})))
            self.events.put(("progress", ((step - 1) + value) / steps * 100))

        self._log(f"[{step}/{steps}] Đang đăng X {item.path.name}...")
        try:
            media_id = self.x_client.upload_video(item.path, progress, self.cancel_event)
            post_id = self.x_client.post(item.x_text, media_id)
        except InterruptedError:
            self.events.put(("row", (iid, {"x_status": "Đã dừng"})))
            raise
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("row", (iid, {"x_status": f"Lỗi: {exc}"})))
            return False
        x_upload.remember_post(item.path, post_id, self.x_client.username, item.x_text)
        self.events.put(("row", (iid, {"x_status": f"Xong: {post_id}", "x_post_id": post_id})))
        return True

    def _post_tiktok(self, iid: str, item: UploadItem, step: int, steps: int) -> bool:
        """Raises TikTokLimitError when no further draft can go through (pending limit...)."""
        assert self.tiktok_client is not None

        def progress(value: float) -> None:
            self.events.put(("row", (iid, {"tiktok_status": f"Đang gửi {value * 100:.0f}%"})))
            self.events.put(("progress", ((step - 1) + value) / steps * 100))

        self._log(f"[{step}/{steps}] Đang gửi draft TikTok {item.path.name}...")
        problem = tiktok_upload.check_video(item.path)
        if problem:
            self.events.put(("row", (iid, {"tiktok_status": f"Bỏ qua: {problem}"})))
            return False
        try:
            if isinstance(self.tiktok_client, ZernioTikTokClient):
                caption, when = self._tiktok_plan.get(iid, (item.title, ""))
                try:
                    publish_id, status = self.tiktok_client.upload_draft(
                        item.path, progress, self.cancel_event, caption=caption, scheduled_for=when,
                    )
                except ZernioStop as exc:
                    # Bad key, daily cap...: the next videos would fail the same way.
                    raise TikTokLimitError(str(exc)) from exc
            else:
                publish_id, status = self.tiktok_client.upload_draft(item.path, progress, self.cancel_event)
        except InterruptedError:
            self.events.put(("row", (iid, {"tiktok_status": "Đã dừng"})))
            raise
        except TikTokLimitError as exc:
            self.events.put(("row", (iid, {"tiktok_status": f"Lỗi: {exc}"})))
            raise
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("row", (iid, {"tiktok_status": f"Lỗi: {exc}"})))
            return False
        account = self.tiktok_client.account.open_id if self.tiktok_client.account else ""
        tiktok_upload.remember_draft(item.path, publish_id, account, status)
        if status == "SCHEDULED":
            try:
                when = describe(datetime.fromisoformat(item.publish_at), i18n.english())
            except ValueError:
                when = item.publish_at
            text = f"Đã lên lịch {when}"
        else:
            text = "Đã vào hộp thư TikTok" if status == "SEND_TO_USER_INBOX" else "Đã đăng" if status == "PUBLISH_COMPLETE" else "Đã gửi, TikTok đang xử lý"
        self.events.put(("row", (iid, {"tiktok_status": text, "tiktok_publish_id": publish_id})))
        return True

    def _post_facebook(self, api: Any, iid: str, item: UploadItem, step: int, steps: int) -> bool:
        """Raises ZernioStop when the next posts would fail the same way (bad key, cap...)."""
        page = self._fb_run_page
        assert page is not None

        def progress(value: float) -> None:
            self.events.put(("row", (iid, {"fb_status": f"Đang gửi {value * 100:.0f}%"})))
            self.events.put(("progress", ((step - 1) + value) / steps * 100))

        caption, when = self._fb_plan.get(iid, (item.title, ""))
        kind = facebook_zernio.KIND_VIDEO
        try:
            info = probe_media(item.path)
            duration = info.duration
            fits_reel = facebook_zernio.REEL_MIN_SECONDS <= duration <= facebook_zernio.REEL_MAX_SECONDS
            if self._fb_run_kind == FB_KIND_REEL or (self._fb_run_kind == FB_KIND_AUTO and fits_reel and info.height > info.width):
                kind = facebook_zernio.KIND_REEL
        except Exception:  # noqa: BLE001
            duration = None
        post = facebook_zernio.FbPost(kind, [item.path], caption, title=item.title.strip()[:255], when=when)
        problem = facebook_zernio.check(post, duration)
        if problem:
            self.events.put(("row", (iid, {"fb_status": f"Bỏ qua: {problem}"})))
            return False
        self._log(f"[{step}/{steps}] Đang gửi Facebook ({'Reel' if kind == facebook_zernio.KIND_REEL else 'video'}) {item.path.name}...")
        try:
            post.post_id, status, post.url = facebook_zernio.publish(api, page, post, progress, self.cancel_event)
        except InterruptedError:
            self.events.put(("row", (iid, {"fb_status": "Đã dừng"})))
            raise
        except zernio_upload.ZernioStop:
            raise
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("row", (iid, {"fb_status": f"Lỗi: {exc}"})))
            return False
        post.status = status
        facebook_zernio.remember(page, post)
        label = "Reel" if kind == facebook_zernio.KIND_REEL else "Video"
        if status == "scheduled":
            try:
                text = f"{label} lên lịch {describe(datetime.fromisoformat(when), i18n.english())}"
            except ValueError:
                text = f"{label} đã lên lịch"
        else:
            text = f"{label} đã đăng" if status == "published" else f"{label} đã gửi, đang xử lý"
        self.events.put(("row", (iid, {"fb_status": text, "fb_post_id": post.post_id})))
        return True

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
                    if "thumbnail" in changes and iid == self.current:
                        self.thumb_var.set(str(item.thumbnail))
                        self._show_preview(item.thumbnail)
                    if "thumbnail_prompt" in changes and iid == self.current:
                        self.prompt_text.delete("1.0", "end")
                        self.prompt_text.insert("1.0", item.thumbnail_prompt)
                    self._refresh(iid)
                    self._update_count()
                elif kind == "youtube_error":
                    self._connecting.discard("youtube")
                    account, error = payload
                    if account is self.account:
                        self.channel_var.set(f"{account.channel}: chưa kết nối được")
                        self.status_var.set(f"YouTube: {error}")
                elif kind == "relogin":
                    self._connecting.discard("youtube")
                    account, error = payload
                    if account is not self.account or (self.worker and self.worker.is_alive()):
                        # Another channel was picked meanwhile, or a job is running: no popup now.
                        if account is self.account:
                            self.channel_var.set(f"{account.channel}: cần đăng nhập lại")
                        continue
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
                    account, uploader, playlists, background = payload
                    if background:
                        self._connecting.discard("youtube")
                    if background and account is not self.account:
                        continue  # another channel was picked while this one was connecting
                    self.account, self.uploader = account, uploader
                    # The project this channel used last is picked again next time.
                    used = str(uploader.client_secret)
                    if account.client_secret != used:
                        account.client_secret = used
                        save_accounts(self.accounts)
                    if self.client is None or Path(self.client.path) != Path(used):
                        self.client = next((c for c in self.clients if Path(c.path) == Path(used)), self.client)
                    self._refresh_clients()
                    self._refresh_accounts()
                    if not background:
                        self._set_busy(False)
                    self.channel_var.set(account.channel)
                    self.status_var.set(f"Đã kết nối kênh: {account.label()}")
                    self.playlist_ids = {NO_PLAYLIST: ""}
                    self.playlist_ids.update({title: pid for pid, title in playlists})
                    self.playlist_combo.configure(values=list(self.playlist_ids))
                    saved = next((t for t, pid in self.playlist_ids.items() if pid and pid == self._saved_playlist), None)
                    self.playlist_var.set(saved or NO_PLAYLIST)
                elif kind == "channel_videos":
                    account, uploader, videos = payload
                    self._set_busy(False)
                    if not videos:
                        messagebox.showinfo("Kênh chưa có video", "Không tìm thấy video nào trên kênh.", parent=self.window)
                    else:
                        self._show_channel_videos(account, uploader, videos)
                elif kind == "x_connected":
                    self._connecting.discard("x")
                    account, client = payload
                    if account is self.x_account or self.x_account is None or account.user_id == self.x_account.user_id:
                        self.x_account, self.x_client = account, client
                        self._refresh_x_accounts()
                        self.x_status_var.set(f"Đã kết nối X: @{client.username}")
                elif kind == "x_error":
                    self._connecting.discard("x")
                    account, error = payload
                    if account is self.x_account:
                        self.x_client = None
                        self.x_status_var.set(f"@{account.username}: cần Thêm tài khoản X lại")
                        self.status_var.set(f"X: {error}")
                elif kind == "tiktok_connected":
                    self._connecting.discard("tiktok")
                    account, client = payload
                    if account is self.tiktok_account or self.tiktok_account is None or account.open_id == self.tiktok_account.open_id:
                        self.tiktok_account, self.tiktok_client = account, client
                        self._refresh_tiktok_accounts()
                        self.tiktok_status_var.set(f"Đã kết nối TikTok: {client.display_name}")
                        self._schedule_soon()
                elif kind == "tiktok_error":
                    self._connecting.discard("tiktok")
                    account, error = payload
                    if account is self.tiktok_account:
                        self.tiktok_client = None
                        self.tiktok_status_var.set(f"{account.display_name}: cần Thêm tài khoản TikTok lại")
                        self.status_var.set(f"TikTok: {error}")
                elif kind == "client_switched":
                    self.client = payload
                    self._refresh_clients()
                    self._save_settings()
                elif kind == "idle":
                    self._refresh_clients()  # today's upload count per project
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
        self.x_login_button.configure(state=state)
        self.tiktok_login_button.configure(state=state)
        self.thumb_one_button.configure(state=state)
        self.thumb_all_button.configure(state=state)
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
    """Build an upload row from a *_meta.json written by the Gemini metadata step, or, when that
    has no title, from a metadata CSV / <stem>.txt next to the video (see sidecar_meta)."""
    meta = meta or {}
    if not str(meta.get("title", "")).strip():
        meta = sidecar_meta.lookup(video) or meta
    tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
    thumbnail = meta.get("thumbnail")
    return UploadItem(
        path=video,
        title=str(meta.get("title", "")).strip() or fallback_title or video.stem,
        description=str(meta.get("description", "")).strip(),
        tags=clean_tags([str(tag) for tag in tags]),
        thumbnail=thumbnail if isinstance(thumbnail, Path) else None,
        thumbnail_prompt=str(meta.get("thumbnail_prompt", "")).strip(),
        x_text=str(meta.get("x_text", "") or "").strip(),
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
