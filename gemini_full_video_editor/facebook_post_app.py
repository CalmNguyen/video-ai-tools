from __future__ import annotations

import queue
import threading
import traceback
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import facebook_zernio as fb
from . import sidecar_meta
from .facebook_zernio import FacebookPage, FbPost
from .media_utils import probe_media
from .ui_fit import scroll_body
from .zernio_upload import DASHBOARD_URL, ZernioApi, ZernioStop, load_settings, save_settings


KIND_LABELS = {
    fb.KIND_REEL: "Reel",
    fb.KIND_VIDEO: "Video thường",
    fb.KIND_PHOTO: "Ảnh",
    fb.KIND_TEXT: "Bài chữ",
    fb.KIND_STORY: "Story",
}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm"}
VIDEO_TYPES = (("Video", " ".join(f"*{e}" for e in sorted(VIDEO_EXTS))), ("All files", "*.*"))
IMAGE_TYPES = (("Ảnh", " ".join(f"*{e}" for e in sorted(fb.IMAGE_MIME))), ("All files", "*.*"))
STATUS_LABELS = {
    "published": "Đã đăng",
    "scheduled": "Đã lên lịch",
    "processing": "Đang xử lý",
    "pending": "Đang chờ",
    "publishing": "Đang đăng",
    "uploading": "Đang tải lên",
    "failed": "Lỗi",
    "cancelled": "Đã huỷ",
}


def _kind_of(label: str) -> str:
    return next((k for k, v in KIND_LABELS.items() if v == label), fb.KIND_VIDEO)


class FacebookPostWindow:
    """Queue of posts for one Facebook Page, posted now or scheduled through Zernio."""

    def __init__(self, window: tk.Tk | tk.Toplevel):
        self.window = window
        self.window.title("Đăng Facebook Fanpage (Reel, video, ảnh, bài viết) qua Zernio")
        self.window.geometry("1250x820")
        self.window.minsize(960, 640)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.closed = False
        self.posts: dict[str, FbPost] = {}
        self.durations: dict[Path, float] = {}
        self.next_id = 0
        self.current: str | None = None
        self.loading_editor = False
        self.pages: list[FacebookPage] = fb.load_pages()

        settings = load_settings()
        self.page_var = tk.StringVar()
        self.kind_var = tk.StringVar()
        self.title_var = tk.StringVar()
        self.comment_var = tk.StringVar()
        self.when_var = tk.StringVar()
        self.mode_var = tk.StringVar(value=str(settings.get("facebook_mode") or "schedule"))
        start = (datetime.now() + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        self.start_var = tk.StringVar(value=start.strftime("%Y-%m-%d %H:%M"))
        self.gap_var = tk.StringVar(value=str(settings.get("facebook_gap_minutes") or 180))
        self.status_var = tk.StringVar(
            value="Bấm 'Zernio key + tải fanpage' nếu chưa có trang, thêm video/ảnh, sửa caption rồi Đăng."
            if not self.pages else "Thêm video/ảnh/bài chữ, sửa caption, chọn giờ rồi bấm Đăng / Lên lịch."
        )
        self._build_ui()
        self._fill_pages(settings.get("facebook_page", ""))
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self.window.after(100, self._flush_events)

    # ---------- UI ----------
    def _build_ui(self) -> None:
        main = ttk.Frame(scroll_body(self.window), padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=1)

        top = ttk.Frame(main)
        top.grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="Fanpage").pack(side="left")
        self.page_box = ttk.Combobox(top, textvariable=self.page_var, state="readonly", width=40)
        self.page_box.pack(side="left", padx=6)
        ttk.Button(top, text="Zernio key + tải fanpage...", command=self._setup).pack(side="left")
        ttk.Button(top, text="Mở Zernio (kết nối Facebook)", command=lambda: webbrowser.open("https://zernio.com/dashboard")).pack(side="left", padx=6)

        body = ttk.Panedwindow(main, orient="horizontal")
        body.grid(row=1, column=0, sticky="nsew", pady=(8, 0))

        # Left: queue.
        left = ttk.Frame(body)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)
        body.add(left, weight=3)
        bar = ttk.Frame(left)
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Button(bar, text="Thêm video...", command=self._add_videos).pack(side="left")
        ttk.Button(bar, text="Thêm ảnh (1 bài)...", command=self._add_photos).pack(side="left", padx=4)
        ttk.Button(bar, text="Bài chữ", command=self._add_text).pack(side="left")
        ttk.Button(bar, text="Xoá", command=self._remove).pack(side="left", padx=4)
        ttk.Button(bar, text="↑", width=3, command=lambda: self._move(-1)).pack(side="left")
        ttk.Button(bar, text="↓", width=3, command=lambda: self._move(1)).pack(side="left", padx=(2, 0))
        self.tree = ttk.Treeview(left, columns=("kind", "file", "caption", "when", "status"), show="headings", selectmode="extended")
        for column, title, width in (("kind", "Loại", 80), ("file", "File", 170), ("caption", "Caption", 260), ("when", "Giờ đăng", 120), ("status", "Trạng thái", 130)):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        scroll.grid(row=1, column=1, sticky="ns", pady=(4, 0))
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._on_select())
        self.tree.bind("<Double-1>", lambda _e: self._open_url())

        # Right: editor for the selected post.
        right = ttk.LabelFrame(body, text="Bài đang chọn", padding=8)
        right.columnconfigure(1, weight=1)
        right.rowconfigure(1, weight=1)
        body.add(right, weight=2)
        ttk.Label(right, text="Loại").grid(row=0, column=0, sticky="w")
        self.kind_box = ttk.Combobox(right, textvariable=self.kind_var, values=list(KIND_LABELS.values()), state="readonly", width=14)
        self.kind_box.grid(row=0, column=1, sticky="w")
        ttk.Label(right, text="Caption").grid(row=1, column=0, sticky="nw", pady=(6, 0))
        self.caption_text = tk.Text(right, height=12, wrap="word", undo=True, font=("Segoe UI", 10))
        self.caption_text.grid(row=1, column=1, sticky="nsew", pady=(6, 0))
        ttk.Label(right, text="Tiêu đề Reel").grid(row=2, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(right, textvariable=self.title_var).grid(row=2, column=1, sticky="ew", pady=(6, 0))
        ttk.Label(right, text="Bình luận đầu").grid(row=3, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(right, textvariable=self.comment_var).grid(row=3, column=1, sticky="ew", pady=(6, 0))
        ttk.Label(right, text="(ví dụ link tải app / link web, tự comment ngay khi bài lên)", foreground="#555").grid(row=4, column=1, sticky="w")
        ttk.Label(right, text="Giờ đăng").grid(row=5, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(right, textvariable=self.when_var, width=18).grid(row=5, column=1, sticky="w", pady=(6, 0))
        ttk.Label(right, text="YYYY-MM-DD HH:MM theo giờ máy; trống = đăng ngay", foreground="#555").grid(row=6, column=1, sticky="w")
        self.hint_var = tk.StringVar()
        ttk.Label(right, textvariable=self.hint_var, foreground="#b45309", wraplength=380, justify="left").grid(row=7, column=0, columnspan=2, sticky="w", pady=(8, 0))
        for var in (self.kind_var, self.title_var, self.comment_var, self.when_var):
            var.trace_add("write", lambda *_: self._save_editor())
        self.caption_text.bind("<KeyRelease>", lambda _e: self._save_editor())

        # Bottom: timing + run.
        timing = ttk.LabelFrame(main, text="Thời gian đăng", padding=6)
        timing.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        ttk.Radiobutton(timing, text="Đăng ngay tất cả", value="now", variable=self.mode_var).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(timing, text="Lên lịch (Zernio tự đăng đúng giờ, tắt máy cũng được)", value="schedule", variable=self.mode_var).grid(row=0, column=1, columnspan=5, sticky="w", padx=(12, 0))
        ttk.Label(timing, text="Bắt đầu").grid(row=1, column=1, sticky="w", padx=(12, 0), pady=(4, 0))
        ttk.Entry(timing, textvariable=self.start_var, width=17).grid(row=1, column=2, sticky="w", pady=(4, 0))
        ttk.Label(timing, text="cách nhau (phút)").grid(row=1, column=3, sticky="w", padx=(10, 0), pady=(4, 0))
        ttk.Spinbox(timing, from_=10, to=10080, increment=30, textvariable=self.gap_var, width=7).grid(row=1, column=4, sticky="w", pady=(4, 0))
        ttk.Button(timing, text="Chia giờ cho các bài chưa đăng", command=self._spread).grid(row=1, column=5, sticky="w", padx=(10, 0), pady=(4, 0))

        run = ttk.Frame(main)
        run.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        self.post_button = ttk.Button(run, text="Đăng / Lên lịch các bài chưa đăng", command=self._start)
        self.post_button.pack(side="left")
        self.stop_button = ttk.Button(run, text="Dừng", command=self._stop, state="disabled")
        self.stop_button.pack(side="left", padx=4)
        ttk.Button(run, text="Cập nhật trạng thái", command=self._refresh).pack(side="left")
        ttk.Button(run, text="Mở bài trên Facebook", command=self._open_url).pack(side="left", padx=4)
        self.progress = ttk.Progressbar(main, mode="determinate", maximum=100)
        self.progress.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(main, textvariable=self.status_var, wraplength=1100, justify="left").grid(row=5, column=0, sticky="w", pady=(4, 0))
        self.log = tk.Text(main, height=6, wrap="word", state="disabled")
        self.log.grid(row=6, column=0, sticky="ew", pady=(4, 0))
        self._set_editor_state(False)

    # ---------- pages ----------
    def _fill_pages(self, wanted: str = "") -> None:
        labels = [p.label() for p in self.pages]
        self.page_box.configure(values=labels)
        chosen = next((p.label() for p in self.pages if p.key == wanted), labels[0] if labels else "")
        self.page_var.set(chosen)

    def _page(self) -> FacebookPage | None:
        return next((p for p in self.pages if p.label() == self.page_var.get()), None)

    def _setup(self) -> None:
        settings = load_settings()
        window = tk.Toplevel(self.window)
        window.title("Facebook qua Zernio")
        window.transient(self.window)
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame, justify="left",
            text="1. Trên zernio.com: Connect account → Facebook, đăng nhập và chọn fanpage (bạn phải là Admin/Editor của trang).\n"
                 "2. Dashboard → API keys: tạo key rồi dán vào đây (dùng chung key với TikTok qua Zernio).\n"
                 "3. Bấm 'Kết nối + tải fanpage'.",
        ).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(frame, text="Zernio API key").grid(row=1, column=0, sticky="w", pady=(10, 0), padx=(0, 6))
        key_var = tk.StringVar(value=str(settings.get("api_key", "")))
        ttk.Entry(frame, textvariable=key_var, width=56, show="•").grid(row=1, column=1, columnspan=2, sticky="ew", pady=(10, 0))
        status = tk.StringVar(value=f"Đã có {len(self.pages)} fanpage.")
        ttk.Label(frame, textvariable=status, wraplength=520).grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, columnspan=3, sticky="w", pady=(10, 0))

        def connect() -> None:
            key = key_var.get().strip()
            if not key:
                messagebox.showerror("Thiếu API key", "Dán Zernio API key trước.", parent=window)
                return
            status.set("Đang tải danh sách fanpage...")

            def work() -> None:
                try:
                    pages = fb.facebook_pages(ZernioApi(key))
                except Exception as exc:  # noqa: BLE001
                    self.window.after(0, lambda: status.set(f"Lỗi: {exc}"))
                    return
                save_settings({**load_settings(), "api_key": key})
                fb.save_pages(pages)

                def done() -> None:
                    self.pages = pages
                    self._fill_pages()
                    status.set(
                        f"Xong: {len(pages)} fanpage — " + ", ".join(p.label() for p in pages)
                        if pages else "Key đúng nhưng chưa có Facebook nào kết nối trên Zernio."
                    )

                self.window.after(0, done)

            threading.Thread(target=work, daemon=True).start()

        ttk.Button(buttons, text="Mở Zernio API keys", command=lambda: webbrowser.open(DASHBOARD_URL)).pack(side="left")
        ttk.Button(buttons, text="Kết nối + tải fanpage", command=connect).pack(side="left", padx=6)
        ttk.Button(buttons, text="Đóng", command=window.destroy).pack(side="left")

    # ---------- queue ----------
    def _insert(self, post: FbPost) -> str:
        iid = f"p{self.next_id}"
        self.next_id += 1
        self.posts[iid] = post
        self.tree.insert("", "end", iid=iid)
        self._refresh_row(iid)
        return iid

    def _refresh_row(self, iid: str) -> None:
        post = self.posts[iid]
        files = ", ".join(p.name for p in post.media) if post.media else "—"
        caption = " ".join(post.caption.split())[:80]
        when = post.when or ("ngay" if self.mode_var.get() == "now" else "—")
        self.tree.item(iid, values=(KIND_LABELS.get(post.kind, post.kind), files, caption, when, post.status))

    def _caption_for(self, video: Path) -> tuple[str, str]:
        """(caption, reel title) from the metadata other tools wrote next to the video."""
        try:
            record = sidecar_meta.lookup(video) or {}
        except Exception:  # noqa: BLE001
            record = {}
        title = str(record.get("title") or "").strip()
        description = str(record.get("description") or "").strip()
        caption = "\n\n".join(part for part in (title, description) if part)
        return caption, title

    def _add_videos(self) -> None:
        paths = filedialog.askopenfilenames(title="Chọn video (dọc ≤ 90 giây tự thành Reel)", filetypes=VIDEO_TYPES)
        first = None
        for raw in paths:
            path = Path(raw)
            kind = fb.KIND_VIDEO
            try:
                info = probe_media(path)
                self.durations[path] = info.duration
                if info.height > info.width and fb.REEL_MIN_SECONDS <= info.duration <= fb.REEL_MAX_SECONDS:
                    kind = fb.KIND_REEL
            except Exception:  # noqa: BLE001
                pass
            caption, title = self._caption_for(path)
            iid = self._insert(FbPost(kind, [path], caption, title))
            first = first or iid
        if first:
            self.tree.selection_set(first)
            self.tree.see(first)

    def _add_photos(self) -> None:
        paths = filedialog.askopenfilenames(title=f"Chọn ảnh cho 1 bài (tối đa {fb.MAX_PHOTOS})", filetypes=IMAGE_TYPES)
        if paths:
            iid = self._insert(FbPost(fb.KIND_PHOTO, [Path(p) for p in paths]))
            self.tree.selection_set(iid)

    def _add_text(self) -> None:
        iid = self._insert(FbPost(fb.KIND_TEXT))
        self.tree.selection_set(iid)
        self.caption_text.focus_set()

    def _remove(self) -> None:
        if self._busy():
            return
        for iid in self.tree.selection():
            self.posts.pop(iid, None)
            self.tree.delete(iid)
        self.current = None
        self._set_editor_state(False)

    def _move(self, step: int) -> None:
        for iid in (self.tree.selection() if step < 0 else reversed(self.tree.selection())):
            self.tree.move(iid, "", self.tree.index(iid) + step)

    # ---------- editor ----------
    def _set_editor_state(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.caption_text.configure(state=state)
        self.kind_box.configure(state="readonly" if enabled else "disabled")

    def _on_select(self) -> None:
        selection = self.tree.selection()
        self.current = selection[0] if len(selection) == 1 else None
        if self.current is None:
            self._set_editor_state(False)
            return
        post = self.posts[self.current]
        self.loading_editor = True
        self._set_editor_state(True)
        self.kind_var.set(KIND_LABELS.get(post.kind, ""))
        self.caption_text.delete("1.0", "end")
        self.caption_text.insert("1.0", post.caption)
        self.title_var.set(post.title)
        self.comment_var.set(post.first_comment)
        self.when_var.set(post.when)
        self.loading_editor = False
        self._show_hint(post)

    def _save_editor(self) -> None:
        if self.loading_editor or self.current not in self.posts:
            return
        post = self.posts[self.current]
        post.kind = _kind_of(self.kind_var.get())
        post.caption = self.caption_text.get("1.0", "end").rstrip("\n")
        post.title = self.title_var.get()
        post.first_comment = self.comment_var.get()
        post.when = self.when_var.get().strip()
        self._refresh_row(self.current)
        self._show_hint(post)

    def _duration(self, post: FbPost) -> float | None:
        if post.kind not in (fb.KIND_REEL, fb.KIND_STORY, fb.KIND_VIDEO) or len(post.media) != 1:
            return None
        return self.durations.get(post.media[0])

    def _show_hint(self, post: FbPost) -> None:
        problem = fb.check(post, self._duration(post))
        tips = {
            fb.KIND_REEL: "Reel: video dọc 9:16, 3–90 giây; Facebook cho tối đa 30 Reel / 24 giờ mỗi trang.",
            fb.KIND_STORY: "Story: hiện 24 giờ, không hiện caption, không có bình luận đầu.",
            fb.KIND_PHOTO: f"{len(post.media)} ảnh trong một bài (tối đa {fb.MAX_PHOTOS}).",
            fb.KIND_TEXT: "Bài chữ: link trong caption sẽ tự hiện khung xem trước.",
            fb.KIND_VIDEO: "Video thường lên bảng tin (không giới hạn 90 giây như Reel).",
        }
        self.hint_var.set(("⚠ " + problem) if problem else tips.get(post.kind, ""))

    def _spread(self) -> None:
        start = fb.parse_local(self.start_var.get())
        if start is None:
            messagebox.showerror("Giờ bắt đầu sai", "Ghi giờ bắt đầu kiểu 2026-12-05 19:30.")
            return
        try:
            gap = max(1, int(self.gap_var.get()))
        except ValueError:
            gap = 180
        self.mode_var.set("schedule")
        moment = start
        for iid in self.tree.get_children():
            post = self.posts[iid]
            if post.post_id:
                continue
            post.when = moment.strftime("%Y-%m-%d %H:%M")
            moment += timedelta(minutes=gap)
            self._refresh_row(iid)
        if self.current:
            self._on_select()

    # ---------- run ----------
    def _busy(self) -> bool:
        return bool(self.worker and self.worker.is_alive())

    def _log(self, text: str) -> None:
        self.events.put(("log", text))

    def _start(self) -> None:
        if self._busy():
            return
        page = self._page()
        if page is None:
            messagebox.showinfo("Chưa có fanpage", "Bấm 'Zernio key + tải fanpage...' để kết nối trước.")
            return
        now_mode = self.mode_var.get() == "now"
        jobs: list[tuple[str, FbPost]] = []
        problems: list[str] = []
        for index, iid in enumerate(self.tree.get_children(), start=1):
            post = self.posts[iid]
            if post.post_id:
                continue
            if now_mode:
                post.when = ""
                self._refresh_row(iid)
            elif not post.when:
                problems.append(f"#{index}: chưa có giờ đăng (bấm 'Chia giờ...' hoặc chọn 'Đăng ngay')")
                continue
            problem = fb.check(post, self._duration(post))
            if problem:
                problems.append(f"#{index} {', '.join(p.name for p in post.media) or KIND_LABELS[post.kind]}: {problem}")
                continue
            jobs.append((iid, post))
        if problems:
            messagebox.showerror("Cần sửa trước khi đăng", "\n".join(problems[:15]))
            return
        if not jobs:
            messagebox.showinfo("Không có bài", "Không còn bài nào chưa đăng.")
            return
        repeated = [", ".join(p.name for p in post.media) for _iid, post in jobs if fb.already_posted(page, post)]
        lines = [f"{KIND_LABELS[p.kind]}: {', '.join(m.name for m in p.media) or p.caption[:40]} → {p.when or 'đăng ngay'}" for _i, p in jobs]
        message = f"Đăng {len(jobs)} bài lên trang '{page.label()}':\n\n" + "\n".join(lines[:15])
        if len(lines) > 15:
            message += f"\n... và {len(lines) - 15} bài nữa"
        if repeated:
            message += "\n\n⚠ Đã từng đăng lên trang này: " + "; ".join(repeated[:5])
        if not messagebox.askyesno("Xác nhận đăng Facebook", message):
            return
        settings = load_settings()
        save_settings({**settings, "facebook_page": page.key, "facebook_mode": self.mode_var.get(), "facebook_gap_minutes": self.gap_var.get()})
        try:
            api = ZernioApi(str(settings.get("api_key", "")), self._log)
        except ZernioStop as exc:
            messagebox.showerror("Zernio", str(exc))
            return
        self.cancel_event.clear()
        self.post_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.progress.configure(value=0)
        self.worker = threading.Thread(target=self._worker, args=(api, page, jobs), daemon=True)
        self.worker.start()

    def _worker(self, api: ZernioApi, page: FacebookPage, jobs: list[tuple[str, FbPost]]) -> None:
        done = failed = 0
        for position, (iid, post) in enumerate(jobs):
            if self.cancel_event.is_set():
                break
            name = ", ".join(p.name for p in post.media) or post.caption[:40]
            self.events.put(("row", (iid, "Đang tải lên...")))

            def progress(value: float, position: int = position) -> None:
                self.events.put(("progress", (position + value) / len(jobs) * 100))

            try:
                post.post_id, status, post.url = fb.publish(api, page, post, progress, self.cancel_event)
                post.status = STATUS_LABELS.get(status, status)
                fb.remember(page, post)
                done += 1
                self._log(f"{name}: {post.status}" + (f" {post.when}" if status == "scheduled" else "") + (f" → {post.url}" if post.url else ""))
            except InterruptedError:
                post.status = "Đã dừng"
                self.events.put(("row", (iid, post.status)))
                break
            except ZernioStop as exc:
                post.status = "Lỗi"
                self.events.put(("row", (iid, post.status)))
                self._log(f"{name}: {exc}")
                self._log("Dừng: các bài sau cũng sẽ lỗi giống vậy.")
                failed += 1
                break
            except Exception as exc:  # noqa: BLE001
                post.status = "Lỗi"
                failed += 1
                self._log(f"{name}: {exc}")
                traceback.print_exc()
            self.events.put(("row", (iid, post.status)))
        summary = f"Xong {done}/{len(jobs)} bài lên '{page.label()}'."
        if failed:
            summary += f" {failed} bài lỗi (xem log)."
        if self.cancel_event.is_set():
            summary = f"Đã dừng. Xong {done}/{len(jobs)} bài."
        self.events.put(("done", summary))

    def _stop(self) -> None:
        self.cancel_event.set()
        self.status_var.set("Đang dừng sau bài hiện tại...")

    def _refresh(self) -> None:
        targets = [(iid, post) for iid, post in self.posts.items() if post.post_id]
        if not targets:
            messagebox.showinfo("Chưa có bài", "Chưa có bài nào đã gửi trong danh sách này.")
            return
        try:
            api = ZernioApi(str(load_settings().get("api_key", "")))
        except ZernioStop as exc:
            messagebox.showerror("Zernio", str(exc))
            return
        self.status_var.set("Đang cập nhật trạng thái...")

        def work() -> None:
            for iid, post in targets:
                try:
                    status, url, error = fb.refresh(api, post.post_id)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"{post.post_id}: {exc}")
                    continue
                post.status = STATUS_LABELS.get(status, status)
                post.url = url or post.url
                if error:
                    self._log(f"{', '.join(p.name for p in post.media) or post.post_id}: {error}")
                self.events.put(("row", (iid, post.status)))
            self.events.put(("status", "Đã cập nhật trạng thái."))

        threading.Thread(target=work, daemon=True).start()

    def _open_url(self) -> None:
        if self.current and self.posts[self.current].url.startswith("https://"):
            webbrowser.open(self.posts[self.current].url)

    # ---------- events ----------
    def _flush_events(self) -> None:
        if self.closed:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "row":
                    iid, status = payload
                    if iid in self.posts:
                        self.posts[iid].status = status
                        self._refresh_row(iid)
                elif kind == "progress":
                    self.progress.configure(value=payload)
                elif kind == "log":
                    self.log.configure(state="normal")
                    self.log.insert("end", payload + "\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
                elif kind == "status":
                    self.status_var.set(payload)
                elif kind == "done":
                    self.status_var.set(payload)
                    self.progress.configure(value=100)
                    self.post_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
        except queue.Empty:
            pass
        self.window.after(100, self._flush_events)

    def _on_close(self) -> None:
        if self._busy():
            if not messagebox.askyesno("Đang đăng", "Đang đăng bài. Dừng và đóng?"):
                return
            self.cancel_event.set()
        self.closed = True
        self.window.destroy()


def main() -> None:
    root = tk.Tk()
    FacebookPostWindow(root)
    root.mainloop()
