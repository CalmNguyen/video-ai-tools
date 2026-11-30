from __future__ import annotations

import json
import queue
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from .api_keys import KeyPicker
from .gemini_client import GeminiJsonClient, types as genai_types
from .settings import DEFAULT_MODELS, SettingsStore
from .ui_fit import scroll_body
from .youtube_analysis import (
    OUTPUT_DIR,
    analytics_metrics,
    authorize,
    build_services,
    download_thumbnail,
    explain_api_error,
    list_channel_videos,
    prune_expired_data,
    reach_metrics,
    save_analysis,
)
from .youtube_upload import Account, load_accounts

SETTINGS_PATH = Path(__file__).resolve().parents[1] / "youtube_analysis.settings.json"
MODELS = DEFAULT_MODELS


class YouTubeAnalysisWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("YouTube → Gemini: Phân tích video")
        self.root.geometry("1250x850")
        self.root.minsize(960, 680)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.closed = False
        self.settings = SettingsStore(SETTINGS_PATH)
        prune_expired_data()
        self.accounts: list[Account] = []
        self.videos: dict[str, dict[str, Any]] = {}
        self.run_config: dict[str, Any] = {}
        self.api_key_var = tk.StringVar()
        self.model_var = tk.StringVar(value=MODELS[0])
        self.days_var = tk.StringVar(value="28")
        self.status_var = tk.StringVar(value="Chọn kênh rồi bấm Tải video.")
        self.channel_var = tk.StringVar()
        self._build()
        self._reload_accounts()
        self._load_settings()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(120, self._flush_events)

    def _build(self) -> None:
        body = ttk.Frame(scroll_body(self.root), padding=10)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)

        api = ttk.LabelFrame(body, text="Gemini", padding=7)
        api.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        api.columnconfigure(1, weight=1)
        ttk.Label(api, text="API key").grid(row=0, column=0, sticky="w", padx=(0, 6))
        KeyPicker(api, self.api_key_var).grid(row=0, column=1, sticky="ew")
        ttk.Label(api, text="Model").grid(row=0, column=2, padx=(12, 5))
        ttk.Combobox(api, textvariable=self.model_var, values=MODELS, width=24).grid(row=0, column=3)

        controls = ttk.LabelFrame(body, text="Kênh và dữ liệu YouTube", padding=7)
        controls.grid(row=1, column=0, sticky="ew", pady=(0, 7))
        controls.columnconfigure(1, weight=1)
        ttk.Label(controls, text="Kênh").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.account_combo = ttk.Combobox(controls, textvariable=self.channel_var, state="readonly")
        self.account_combo.grid(row=0, column=1, sticky="ew")
        self.account_combo.bind("<<ComboboxSelected>>", self._on_account_selected)
        ttk.Button(controls, text="Tải lại kênh", command=self._reload_accounts).grid(row=0, column=2, padx=5)
        ttk.Label(controls, text="Khoảng số liệu").grid(row=0, column=3, padx=(8, 5))
        ttk.Combobox(controls, textvariable=self.days_var, values=("7", "28", "90", "365"), width=5, state="readonly").grid(row=0, column=4)
        ttk.Label(controls, text="ngày").grid(row=0, column=5, padx=(3, 10))
        self.load_button = ttk.Button(controls, text="Tải video", command=lambda: self._start("videos"))
        self.load_button.grid(row=0, column=6, padx=3)
        self.metrics_button = ttk.Button(controls, text="Cập nhật số liệu", command=lambda: self._start("metrics"))
        self.metrics_button.grid(row=0, column=7, padx=3)
        self.analyze_button = ttk.Button(controls, text="Phân tích bằng Gemini", command=lambda: self._start("analyze"))
        self.analyze_button.grid(row=0, column=8, padx=3)
        self.all_button = ttk.Button(controls, text="Chạy tất cả", command=lambda: self._start("all"))
        self.all_button.grid(row=0, column=9, padx=3)

        split = ttk.Panedwindow(body, orient="vertical")
        split.grid(row=2, column=0, sticky="nsew")
        list_frame = ttk.LabelFrame(split, text="Video của kênh — nhấp đúp cột Chọn để bật/tắt", padding=5)
        result_frame = ttk.LabelFrame(split, text="Phân tích Gemini", padding=5)
        split.add(list_frame, weight=3)
        split.add(result_frame, weight=2)
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)
        cols = ("selected", "title", "published", "views", "impressions", "ctr", "engagement")
        self.tree = ttk.Treeview(list_frame, columns=cols, show="headings", selectmode="extended")
        for col, label, width in (
            ("selected", "Chọn", 48), ("title", "Title", 360), ("published", "Ngày đăng", 120),
            ("views", "Views", 85), ("impressions", "Impressions", 105), ("ctr", "CTR", 75),
            ("engagement", "Watch time / AVD", 150),
        ):
            self.tree.heading(col, text=label)
            self.tree.column(col, width=width, stretch=(col == "title"), anchor="w" if col == "title" else "center")
        yscroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        xscroll = ttk.Scrollbar(list_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        self.tree.bind("<Double-1>", self._toggle_row)
        list_actions = ttk.Frame(list_frame)
        list_actions.grid(row=2, column=0, sticky="ew", pady=(5, 0))
        ttk.Button(list_actions, text="Chọn tất cả", command=lambda: self._select_all(True)).pack(side="left")
        ttk.Button(list_actions, text="Bỏ chọn tất cả", command=lambda: self._select_all(False)).pack(side="left", padx=5)
        ttk.Button(list_actions, text="Mở YouTube Studio", command=self._open_studio).pack(side="left")
        ttk.Label(list_actions, text="Thumbnail impressions / CTR có thể cần tối đa 24 giờ sau lần kết nối đầu tiên.").pack(side="right")

        result_frame.rowconfigure(0, weight=1)
        result_frame.columnconfigure(0, weight=1)
        self.result_text = scrolledtext.ScrolledText(result_frame, height=12, wrap="word")
        self.result_text.grid(row=0, column=0, sticky="nsew")
        footer = ttk.Frame(body)
        footer.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(footer, textvariable=self.status_var).pack(side="left", fill="x", expand=True)
        self.cancel_button = ttk.Button(footer, text="Dừng", command=self._cancel, state="disabled")
        self.cancel_button.pack(side="right")

    def _load_settings(self) -> None:
        data = self.settings.load()
        self.model_var.set(str(data.get("model", self.model_var.get())) or MODELS[0])
        self.days_var.set(str(data.get("days", "28")))
        self.api_key_var.set(str(data.get("api_key", "")))
        wanted = str(data.get("channel_id", ""))
        index = next((i for i, account in enumerate(self.accounts) if account.channel_id == wanted), 0)
        if self.accounts:
            self.account_combo.current(index)

    def _save_settings(self) -> None:
        account = self._account()
        self.settings.save({
            "model": self.model_var.get().strip(), "days": self.days_var.get(),
            "api_key": self.api_key_var.get().strip(), "channel_id": account.channel_id if account else "",
        })

    def _reload_accounts(self) -> None:
        self.accounts = load_accounts()
        self.account_combo.configure(values=[account.label() for account in self.accounts])
        if self.accounts and self.account_combo.current() < 0:
            self.account_combo.current(0)
        if not self.accounts:
            self.status_var.set("Chưa có kênh. Thêm kênh trước trong cửa sổ Upload YouTube.")

    def _on_account_selected(self, _event: object = None) -> None:
        self.videos.clear()
        for item in self.tree.get_children():
            self.tree.delete(item)
        self._save_settings()

    def _account(self) -> Account | None:
        index = self.account_combo.current()
        return self.accounts[index] if 0 <= index < len(self.accounts) else None

    def _selected_ids(self) -> list[str]:
        return [video_id for video_id in self.videos if self.videos[video_id].get("selected")]

    def _start(self, mode: str) -> None:
        if self.worker and self.worker.is_alive():
            return
        account = self._account()
        if not account:
            messagebox.showerror("Chưa chọn kênh", "Chọn hoặc thêm kênh YouTube trước.", parent=self.root)
            return
        if mode in {"analyze", "all"} and not self._selected_ids():
            messagebox.showinfo("Chưa chọn video", "Tải danh sách video, rồi chọn ít nhất một video để phân tích.", parent=self.root)
            return
        if mode in {"analyze", "all"} and not self.api_key_var.get().strip():
            messagebox.showerror("Thiếu Gemini API key", "Chọn key Gemini Free/Paid ở phía trên.", parent=self.root)
            return
        self._save_settings()
        self.cancel_event.clear()
        self.run_config = {
            "api_key": self.api_key_var.get().strip(),
            "model": self.model_var.get().strip(),
            "days": int(self.days_var.get()),
        }
        self._set_busy(True)
        self.worker = threading.Thread(target=self._work, args=(mode, account, self._selected_ids()), daemon=True)
        self.worker.start()

    def _work(self, mode: str, account: Account, selected_ids: list[str]) -> None:
        try:
            self.events.put(("status", "Đang xác thực YouTube Analytics (chỉ đọc)..."))
            creds = authorize(account, lambda line: self.events.put(("status", line)))
            youtube, analytics, reporting = build_services(creds)
            if mode in {"videos", "all"}:
                videos = list_channel_videos(youtube, account.channel_id)
                selected_set = set(selected_ids)
                for video in videos:
                    video["selected"] = video["video_id"] in selected_set if selected_set else False
                self.events.put(("videos", videos))
                if mode == "videos":
                    self.events.put(("done", f"Đã tải {len(videos)} video từ kênh {account.channel}."))
                    return
                if not selected_set:
                    raise RuntimeError("Hãy tải danh sách video, chọn video cần phân tích rồi bấm Chạy tất cả.")
            else:
                videos = list(self.videos.values())
            by_id = {video["video_id"]: video for video in videos}
            ids = selected_ids if mode in {"metrics", "analyze", "all"} else []
            if not ids:
                raise RuntimeError("Không có video nào được chọn.")

            if mode in {"metrics", "all"}:
                self.events.put(("status", "Đang lấy Analytics theo video..."))
                basic = analytics_metrics(analytics, ids, self.run_config["days"])
                reach, note = self._safe_reach(reporting, creds, ids)
                for video_id in ids:
                    video = by_id[video_id]
                    video["analytics"] = basic.get(video_id, {})
                    video["reach"] = reach.get(video_id, {})
                    if note:
                        video["reach_note"] = note
                self.events.put(("videos", videos))
                if mode == "metrics":
                    self.events.put(("done", note or f"Đã cập nhật chỉ số cho {len(ids)} video."))
                    return

            if mode == "analyze":
                self.events.put(("status", "Đang lấy Analytics và Reach report cho các video đã chọn..."))
                basic = analytics_metrics(analytics, ids, self.run_config["days"])
                reach, note = self._safe_reach(reporting, creds, ids)
                for video_id in ids:
                    by_id[video_id]["analytics"] = basic.get(video_id, {})
                    by_id[video_id]["reach"] = reach.get(video_id, {})
                    if note:
                        by_id[video_id]["reach_note"] = note
                self.events.put(("videos", videos))
            if mode in {"analyze", "all"}:
                for video_id in ids:
                    by_id[video_id]["analytics_period_days"] = self.run_config["days"]
                self._analyze(account, by_id, ids)
            self.events.put(("done", note or f"Hoàn tất {len(ids)} video."))
        except Exception as exc:
            self.events.put(("error", explain_api_error(exc)))
        finally:
            self.events.put(("busy", False))

    def _safe_reach(self, reporting: Any, credentials: Any, ids: list[str]) -> tuple[dict[str, dict[str, Any]], str]:
        try:
            return reach_metrics(reporting, credentials, ids, self.run_config["days"])
        except Exception as exc:
            return {}, "Chưa lấy được impressions/CTR thumbnail: " + explain_api_error(exc)

    def _analyze(self, account: Account, videos: dict[str, dict[str, Any]], ids: list[str]) -> None:
        cancel = self.cancel_event
        model = self.run_config["model"]
        client = GeminiJsonClient(self.run_config["api_key"], model, lambda line: self.events.put(("status", line)), cancel)
        for index, video_id in enumerate(ids, 1):
            if cancel.is_set():
                raise InterruptedError("Đã dừng theo yêu cầu.")
            video = videos[video_id]
            self.events.put(("status", f"Gemini đang phân tích {index}/{len(ids)}: {video.get('title', video_id)}"))
            thumb_path = None
            try:
                thumb_path = download_thumbnail(
                    str(video.get("thumbnail_url", "")),
                    OUTPUT_DIR / account.channel_id / "thumbnails" / f"{video_id}.jpg",
                )
            except Exception as exc:
                video["thumbnail_error"] = str(exc)
            prompt = f"""
Bạn là chuyên gia tối ưu nội dung YouTube. Phân tích dữ liệu video dưới đây cùng thumbnail đính kèm.
Không bịa số liệu. Tách rõ dữ liệu thực tế với giả thuyết. Đánh giá title/description/thumbnail,
hiệu quả reach và mức độ giữ chân. CTR thấp cùng impressions cao có thể gợi ý packaging cần thử;
không kết luận chỉ từ CTR khi dữ liệu ít. Đưa đề xuất cụ thể, ưu tiên việc có tác động lớn và
không biến nội dung thành clickbait. Trả JSON tiếng Việt theo cấu trúc:
{{"summary":"...","what_works":["..."],"issues":["..."],"recommendations":[{{"priority":"cao|vừa|thấp","area":"title|description|thumbnail|content|distribution","change":"...","reason":"..."}}],"title_options":["..."],"description_draft":"...","thumbnail_concept":"...","data_limits":["..."]}}

DỮ LIỆU VIDEO:
{json.dumps(video, ensure_ascii=False, indent=2)}
""".strip()
            contents: Any = prompt
            if thumb_path and genai_types:
                mime = "image/png" if thumb_path.suffix.lower() == ".png" else "image/jpeg"
                contents = [genai_types.Part.from_bytes(data=thumb_path.read_bytes(), mime_type=mime), prompt]
            result = client.generate_json(contents, f"YouTube {video_id}", max_output_tokens=6000)
            saved = {
                "channel_id": account.channel_id,
                "video": video,
                "analysis": result,
                "model": model,
                "analyzed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "analytics_days": self.run_config["days"],
                "api_data_expires_after_days": 30,
            }
            path = save_analysis(account.channel_id, video_id, saved)
            self.events.put(("analysis", (video_id, video.get("title", ""), result, str(path))))

    def _flush_events(self) -> None:
        if self.closed:
            return
        while True:
            try:
                event, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "status":
                self.status_var.set(str(payload))
            elif event == "videos":
                self._populate(payload)
            elif event == "analysis":
                video_id, title, result, path = payload
                self._show_analysis(title, result, path)
            elif event == "done":
                self.status_var.set(str(payload))
            elif event == "error":
                self.status_var.set("Có lỗi trong quá trình chạy.")
                messagebox.showerror("YouTube/Gemini", str(payload), parent=self.root)
            elif event == "busy":
                self._set_busy(bool(payload))
        self.root.after(120, self._flush_events)

    def _populate(self, videos: list[dict[str, Any]]) -> None:
        self.videos = {video["video_id"]: video for video in videos}
        for item in self.tree.get_children():
            self.tree.delete(item)
        for video in videos:
            self.tree.insert("", "end", iid=video["video_id"], values=self._row(video))

    @staticmethod
    def _row(video: dict[str, Any]) -> tuple[str, ...]:
        analytics = video.get("analytics", {})
        reach = video.get("reach", {})
        date_text = str(video.get("published_at", ""))[:10]
        impressions = reach.get("thumbnail_impressions")
        ctr = reach.get("thumbnail_ctr")
        watch = analytics.get("estimatedMinutesWatched")
        avd = analytics.get("averageViewDuration")
        engagement = "—"
        if watch is not None or avd is not None:
            engagement = f"{float(watch or 0):.0f} phút / {float(avd or 0):.0f}s"
        return (
            "☑" if video.get("selected") else "☐", str(video.get("title", "")), date_text,
            f"{int(video.get('views', 0)):,}", f"{int(impressions):,}" if impressions is not None else "—",
            f"{float(ctr) * 100:.2f}%" if ctr is not None else "—", engagement,
        )

    def _toggle_row(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        if not row or row not in self.videos:
            return
        self.videos[row]["selected"] = not self.videos[row].get("selected", False)
        self.tree.item(row, values=self._row(self.videos[row]))

    def _select_all(self, selected: bool) -> None:
        for video_id, video in self.videos.items():
            video["selected"] = selected
            self.tree.item(video_id, values=self._row(video))

    def _show_analysis(self, title: str, result: Any, path: str) -> None:
        self.result_text.insert("end", f"\n{'=' * 72}\n{title}\n\n")
        if isinstance(result, dict):
            for key, value in result.items():
                self.result_text.insert("end", f"{key.replace('_', ' ').title()}:\n")
                if isinstance(value, list):
                    for item in value:
                        self.result_text.insert("end", f"  • {item}\n")
                elif isinstance(value, dict):
                    self.result_text.insert("end", json.dumps(value, ensure_ascii=False, indent=2) + "\n")
                else:
                    self.result_text.insert("end", f"{value}\n")
        else:
            self.result_text.insert("end", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        self.result_text.insert("end", f"\nĐã lưu: {path}\n")
        self.result_text.see("end")

    def _open_studio(self) -> None:
        import webbrowser
        selection = self.tree.selection()
        if selection:
            webbrowser.open(f"https://studio.youtube.com/video/{selection[0]}/edit")

    def _set_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        for button in (self.load_button, self.metrics_button, self.analyze_button, self.all_button):
            button.configure(state=state)
        self.cancel_button.configure(state="normal" if busy else "disabled")

    def _cancel(self) -> None:
        self.cancel_event.set()
        self.status_var.set("Đang dừng sau bước hiện tại...")

    def _on_close(self) -> None:
        self.closed = True
        self.cancel_event.set()
        self._save_settings()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    YouTubeAnalysisWindow(root)
    root.mainloop()

