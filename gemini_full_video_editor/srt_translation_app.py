from __future__ import annotations

import json
import queue
import re
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

from .api_keys import KeyPicker
from .gemini_client import GeminiJsonClient
from .settings import SettingsStore
from .srt_translation import (
    ModelLimitReached,
    ModelRateGate,
    SrtDocument,
    chunk_cues,
    extract_context,
    fix_pronouns,
    model_batch_size,
    parse_document,
    quota_kind,
    retry_after,
    review_pronouns,
    translate_chunk,
)
from .srt_utils import read_text_file
from .ui_fit import scroll_body

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = PACKAGE_ROOT / "gemini_srt_translation.settings.json"
MODEL_ROTATION = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
)
DEFAULT_ROTATION = ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
LANGUAGES = {
    "Tiếng Việt": "vi", "English": "en", "Español": "es", "Português": "pt",
    "Français": "fr", "Deutsch": "de", "Italiano": "it", "日本語": "ja",
    "한국어": "ko", "中文（简体）": "zh-CN", "中文（繁體）": "zh-TW",
    "ไทย": "th", "Bahasa Indonesia": "id", "Bahasa Melayu": "ms",
    "हिन्दी": "hi", "العربية": "ar", "Русский": "ru", "Türkçe": "tr",
    "Polski": "pl", "Українська": "uk", "Nederlands": "nl", "Svenska": "sv",
}
DEFAULT_PRONOUN_PROMPT = (
    "Chỉ sửa cách xưng hô, đại từ và kính ngữ cho đúng quan hệ nhân vật và nhất quán toàn đoạn. "
    "Giữ nguyên ý, giọng điệu, tên riêng, thuật ngữ và dấu câu không liên quan. Nếu chưa đủ căn cứ "
    "xác định giới tính/quan hệ, dùng cách nói trung tính thay vì đoán. Không thay timestamp."
)


class SrtTranslationWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Dịch SRT + kiểm tra xưng hô bằng Gemini")
        self.root.geometry("1320x960")
        self.root.minsize(1050, 760)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.rate_gate = ModelRateGate(self.cancel_event)
        self.worker: threading.Thread | None = None
        self.closed = False
        self.settings = SettingsStore(SETTINGS_PATH)
        self.items: dict[str, dict[str, Any]] = {}
        self.api_key_var = tk.StringVar()
        self.language_var = tk.StringVar(value="Tiếng Việt")
        self.flash_batch_var = tk.StringVar(value="200")
        self.lite_batch_var = tk.StringVar(value="25")
        self.flash_rpm_var = tk.StringVar(value="5")
        self.lite_rpm_var = tk.StringVar(value="10")
        self.workers_var = tk.StringVar(value="3")
        self.rotation_models: list[str] = list(DEFAULT_ROTATION)
        self._model_drag: tuple[str, int] | None = None
        self.status_var = tk.StringVar(value="Thêm một hoặc nhiều file SRT, chọn ngôn ngữ rồi bấm Dịch + rà xưng hô.")
        self.current_iid: str | None = None
        self._build()
        self._load_settings()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(120, self._flush_events)

    def _build(self) -> None:
        main = ttk.Frame(scroll_body(self.root), padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(3, weight=1)
        main.rowconfigure(4, weight=1)

        api = ttk.LabelFrame(main, text="Gemini", padding=6)
        api.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        api.columnconfigure(1, weight=1)
        ttk.Label(api, text="API key (Free / Paid)").grid(row=0, column=0, sticky="w", padx=(0, 6))
        KeyPicker(api, self.api_key_var).grid(row=0, column=1, sticky="ew")
        ttk.Label(api, text="Ngôn ngữ đích").grid(row=0, column=2, padx=(12, 5))
        self.language_combo = ttk.Combobox(api, textvariable=self.language_var, values=tuple(LANGUAGES), width=22)
        self.language_combo.grid(row=0, column=3, sticky="w")
        ttk.Label(api, text="(có thể gõ ngôn ngữ khác)", foreground="#666").grid(row=0, column=4, padx=(6, 0))

        model_frame = ttk.LabelFrame(main, text="Danh sách model mẫu và thứ tự xoay vòng", padding=6)
        model_frame.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        samples = ttk.Frame(model_frame)
        samples.grid(row=0, column=0, rowspan=4, sticky="nsw")
        ttk.Label(samples, text="Model mẫu").pack(anchor="w")
        self.sample_list = tk.Listbox(samples, selectmode="browse", height=5, width=29, exportselection=False)
        for model in MODEL_ROTATION:
            self.sample_list.insert("end", model)
        self.sample_list.pack(fill="y", expand=True)
        self.sample_list.bind("<Double-Button-1>", self._add_sample_model)
        self.sample_list.bind("<ButtonPress-1>", lambda event: self._model_drag_start("sample", event))

        model_actions = ttk.Frame(model_frame)
        model_actions.grid(row=0, column=1, rowspan=4, padx=8)
        ttk.Button(model_actions, text="Thêm →", command=self._add_selected_model).pack(fill="x", pady=(18, 4))
        ttk.Button(model_actions, text="Model tùy chỉnh...", command=self._add_custom_model).pack(fill="x", pady=4)

        rotation = ttk.Frame(model_frame)
        rotation.grid(row=0, column=2, rowspan=4, sticky="nsw")
        ttk.Label(rotation, text="Thứ tự xoay vòng · kéo để sắp xếp").pack(anchor="w")
        self.model_list = tk.Listbox(rotation, selectmode="browse", height=5, width=34, exportselection=False)
        self.model_list.pack(fill="y", expand=True)
        self.model_list.bind("<ButtonPress-1>", lambda event: self._model_drag_start("rotation", event))
        self.root.bind_all("<ButtonRelease-1>", self._model_drag_end, add="+")
        model_edit = ttk.Frame(rotation)
        model_edit.pack(fill="x", pady=(4, 0))
        ttk.Button(model_edit, text="Sửa ID", command=self._edit_rotation_model).pack(side="left")
        ttk.Button(model_edit, text="Xóa", command=self._delete_rotation_model).pack(side="left", padx=5)

        options = ttk.Frame(model_frame)
        options.grid(row=0, column=3, sticky="nw", padx=(12, 0))
        ttk.Label(options, text="Flash · RPM").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(options, textvariable=self.flash_rpm_var, from_=1, to=60, width=5).grid(row=0, column=1, padx=5)
        ttk.Label(options, text="cue/batch").grid(row=0, column=2, sticky="w", padx=(8, 0))
        ttk.Spinbox(options, textvariable=self.flash_batch_var, from_=1, to=500, increment=10, width=6).grid(row=0, column=3, padx=5)
        ttk.Label(options, text="Flash-Lite · RPM").grid(row=1, column=0, sticky="w", pady=(5, 0))
        ttk.Spinbox(options, textvariable=self.lite_rpm_var, from_=1, to=60, width=5).grid(row=1, column=1, padx=5, pady=(5, 0))
        ttk.Label(options, text="cue/batch").grid(row=1, column=2, sticky="w", padx=(8, 0), pady=(5, 0))
        ttk.Spinbox(options, textvariable=self.lite_batch_var, from_=1, to=300, increment=5, width=6).grid(row=1, column=3, padx=5, pady=(5, 0))
        ttk.Label(options, text="Batch chạy song song").grid(row=2, column=0, sticky="w", pady=(5, 0))
        ttk.Spinbox(options, textvariable=self.workers_var, from_=1, to=12, width=6).grid(row=2, column=1, padx=5, pady=(5, 0))
        ttk.Label(options, text="Ưu tiên theo thứ tự xoay vòng; mặc định Flash 200, Lite 25.", foreground="#666").grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))

        actions = ttk.Frame(main)
        actions.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        self.add_button = ttk.Button(actions, text="Thêm file SRT...", command=self._add_files)
        self.add_button.pack(side="left")
        self.clear_button = ttk.Button(actions, text="Xóa danh sách", command=self._clear_files)
        self.clear_button.pack(side="left", padx=5)
        self.translate_button = ttk.Button(actions, text="Dịch + rà xưng hô", command=self._start_translate)
        self.translate_button.pack(side="left", padx=(10, 4))
        self.review_button = ttk.Button(actions, text="Rà xưng hô lại", command=self._start_review)
        self.review_button.pack(side="left", padx=4)
        self.fix_button = ttk.Button(actions, text="Sửa xưng hô được chọn", command=self._start_fix)
        self.fix_button.pack(side="left", padx=4)
        ttk.Button(actions, text="Lưu file đang xem", command=self._save_current).pack(side="left", padx=(10, 4))
        ttk.Button(actions, text="Lưu tất cả", command=self._save_all).pack(side="left", padx=4)
        self.stop_button = ttk.Button(actions, text="Dừng", command=self._stop, state="disabled")
        self.stop_button.pack(side="right")

        upper = ttk.Panedwindow(main, orient="horizontal")
        upper.grid(row=3, column=0, sticky="nsew", pady=(0, 6))
        file_frame = ttk.LabelFrame(upper, text="File SRT trong batch", padding=4)
        file_frame.columnconfigure(0, weight=1)
        file_frame.rowconfigure(0, weight=1)
        self.file_tree = ttk.Treeview(file_frame, columns=("file", "lines", "cues", "status", "issues", "preview"), show="headings", selectmode="browse")
        for column, label, width in (
            ("file", "File đầu vào", 190), ("lines", "Dòng", 55), ("cues", "Cue", 50),
            ("status", "Trạng thái", 105), ("issues", "Xưng hô", 58), ("preview", "Xem", 42),
        ):
            self.file_tree.heading(column, text=label)
            self.file_tree.column(column, width=width, stretch=column == "file", anchor="center" if column != "file" else "w")
        self.file_tree.grid(row=0, column=0, sticky="nsew")
        files_scroll = ttk.Scrollbar(file_frame, orient="vertical", command=self.file_tree.yview)
        files_scroll.grid(row=0, column=1, sticky="ns")
        self.file_tree.configure(yscrollcommand=files_scroll.set)
        self.file_tree.bind("<<TreeviewSelect>>", self._file_selected)
        self.file_tree.bind("<Button-1>", self._file_tree_click, add="+")
        self.file_tree.bind("<Double-1>", self._file_tree_double_click, add="+")
        result_frame = ttk.LabelFrame(upper, text="Bản dịch — lỗi xưng hô được tô đỏ", padding=4)
        self.result_text = scrolledtext.ScrolledText(result_frame, wrap="word", undo=True)
        self.result_text.pack(fill="both", expand=True)
        self.result_text.tag_configure("pronoun_issue", foreground="#b00020", background="#ffe2e2", font=("Segoe UI", 10, "bold"))
        upper.add(file_frame, weight=1)
        upper.add(result_frame, weight=3)

        lower = ttk.Panedwindow(main, orient="horizontal")
        lower.grid(row=4, column=0, sticky="nsew")
        issues_frame = ttk.LabelFrame(lower, text="Gemini phát hiện — nhấp đúp Chọn để bật/tắt dòng cần sửa", padding=4)
        issues_frame.columnconfigure(0, weight=1)
        issues_frame.rowconfigure(0, weight=1)
        self.issue_tree = ttk.Treeview(issues_frame, columns=("selected", "cue", "source", "translation", "problem", "suggestion", "confidence"), show="headings", selectmode="extended")
        for column, label, width in (
            ("selected", "Chọn", 45), ("cue", "Cue", 45), ("source", "Nguồn", 160),
            ("translation", "Bản dịch", 180), ("problem", "Vấn đề", 190),
            ("suggestion", "Gợi ý", 170), ("confidence", "Tin cậy", 70),
        ):
            self.issue_tree.heading(column, text=label)
            self.issue_tree.column(column, width=width, stretch=column in {"problem", "translation"})
        self.issue_tree.grid(row=0, column=0, sticky="nsew")
        issue_scroll = ttk.Scrollbar(issues_frame, orient="vertical", command=self.issue_tree.yview)
        issue_scroll.grid(row=0, column=1, sticky="ns")
        self.issue_tree.configure(yscrollcommand=issue_scroll.set)
        self.issue_tree.bind("<Double-1>", self._toggle_issue)
        prompt_frame = ttk.LabelFrame(lower, text="Prompt riêng khi sửa xưng hô được chọn", padding=4)
        self.fix_prompt = scrolledtext.ScrolledText(prompt_frame, wrap="word", height=7, undo=True)
        self.fix_prompt.pack(fill="both", expand=True)
        self.fix_prompt.insert("1.0", DEFAULT_PRONOUN_PROMPT)
        lower.add(issues_frame, weight=3)
        lower.add(prompt_frame, weight=1)

        log_frame = ttk.LabelFrame(main, text="Log tiến độ và lỗi", padding=4)
        log_frame.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        log_frame.columnconfigure(0, weight=1)
        self.log_text = scrolledtext.ScrolledText(log_frame, wrap="word", height=5, state="disabled")
        self.log_text.grid(row=0, column=0, sticky="ew")
        ttk.Button(log_frame, text="Xóa log", command=self._clear_log).grid(row=0, column=1, sticky="n", padx=(5, 0))

        footer = ttk.Frame(main)
        footer.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(footer, textvariable=self.status_var).pack(side="left", fill="x", expand=True)

    def _load_settings(self) -> None:
        data = self.settings.load()
        self.api_key_var.set(str(data.get("api_key", "")))
        self.language_var.set(str(data.get("language", self.language_var.get())))
        self.flash_batch_var.set(str(data.get("flash_batch", self.flash_batch_var.get())))
        self.lite_batch_var.set(str(data.get("lite_batch", self.lite_batch_var.get())))
        self.flash_rpm_var.set(str(data.get("flash_rpm", self.flash_rpm_var.get())))
        self.lite_rpm_var.set(str(data.get("lite_rpm", self.lite_rpm_var.get())))
        self.workers_var.set(str(data.get("workers", self.workers_var.get())))
        prompt = str(data.get("fix_prompt", ""))
        if prompt:
            self.fix_prompt.delete("1.0", "end")
            self.fix_prompt.insert("1.0", prompt)
        saved_models = data.get("models")
        if isinstance(saved_models, list):
            self.rotation_models = list(dict.fromkeys(str(model).strip() for model in saved_models if str(model).strip()))
        self._refresh_rotation_list()

    def _save_settings(self) -> None:
        self.settings.save({
            "api_key": self.api_key_var.get().strip(),
            "language": self.language_var.get().strip(),
            "flash_batch": self.flash_batch_var.get().strip(),
            "lite_batch": self.lite_batch_var.get().strip(),
            "flash_rpm": self.flash_rpm_var.get().strip(),
            "lite_rpm": self.lite_rpm_var.get().strip(),
            "workers": self.workers_var.get().strip(),
            "models": self.rotation_models,
            "fix_prompt": self.fix_prompt.get("1.0", "end-1c").strip(),
        })

    def _refresh_rotation_list(self, selected_index: int | None = None) -> None:
        self.model_list.delete(0, "end")
        for model in self.rotation_models:
            self.model_list.insert("end", model)
        if self.rotation_models:
            index = min(selected_index if selected_index is not None else 0, len(self.rotation_models) - 1)
            self.model_list.selection_set(index)
            self.model_list.activate(index)

    def _model_drag_start(self, source: str, event: tk.Event) -> None:
        widget = self.sample_list if source == "sample" else self.model_list
        index = widget.nearest(event.y)
        if 0 <= index < widget.size():
            widget.selection_clear(0, "end")
            widget.selection_set(index)
            self._model_drag = (source, index)
        else:
            self._model_drag = None

    def _model_drag_end(self, event: tk.Event) -> None:
        drag, self._model_drag = self._model_drag, None
        if not drag:
            return
        target = self.root.winfo_containing(event.x_root, event.y_root)
        if target is not self.model_list:
            return
        source, source_index = drag
        local_y = event.y_root - self.model_list.winfo_rooty()
        if not self.rotation_models or local_y < self.model_list.winfo_height() and local_y > self.model_list.bbox(len(self.rotation_models) - 1)[1] + self.model_list.bbox(len(self.rotation_models) - 1)[3] / 2:
            target_index = len(self.rotation_models)
        else:
            target_index = self.model_list.nearest(local_y)
            if local_y < self.model_list.bbox(0)[1] + self.model_list.bbox(0)[3] / 2:
                target_index = 0
        target_index = max(0, min(target_index, len(self.rotation_models)))
        if source == "sample":
            model = self.sample_list.get(source_index)
            if model in self.rotation_models:
                return
            self.rotation_models.insert(target_index, model)
        else:
            if not self.rotation_models:
                return
            moved = self.rotation_models.pop(source_index)
            target_index = max(0, min(target_index, len(self.rotation_models)))
            self.rotation_models.insert(target_index, moved)
        self._refresh_rotation_list(target_index)

    def _add_sample_model(self, _event: tk.Event | None = None) -> str:
        selection = self.sample_list.curselection()
        if selection:
            model = self.sample_list.get(selection[0])
            if model not in self.rotation_models:
                self.rotation_models.append(model)
                self._refresh_rotation_list(len(self.rotation_models) - 1)
        return "break"

    def _add_selected_model(self) -> None:
        self._add_sample_model()

    def _add_custom_model(self) -> None:
        model = simpledialog.askstring("Model tùy chỉnh", "Nhập model ID Gemini:", parent=self.root)
        if model is None:
            return
        model = model.strip()
        if not model:
            messagebox.showerror("Model không hợp lệ", "Model ID không được để trống.", parent=self.root)
            return
        if model in self.rotation_models:
            messagebox.showinfo("Model đã có", f"{model} đã nằm trong danh sách xoay vòng.", parent=self.root)
            return
        self.rotation_models.append(model)
        self._refresh_rotation_list(len(self.rotation_models) - 1)

    def _edit_rotation_model(self) -> None:
        selection = self.model_list.curselection()
        if not selection:
            return
        index = selection[0]
        old_model = self.rotation_models[index]
        model = simpledialog.askstring("Sửa model ID", "Model ID Gemini:", initialvalue=old_model, parent=self.root)
        if model is None:
            return
        model = model.strip()
        if not model:
            messagebox.showerror("Model không hợp lệ", "Model ID không được để trống.", parent=self.root)
            return
        if model != old_model and model in self.rotation_models:
            messagebox.showinfo("Model đã có", f"{model} đã nằm trong danh sách xoay vòng.", parent=self.root)
            return
        self.rotation_models[index] = model
        self._refresh_rotation_list(index)

    def _delete_rotation_model(self) -> None:
        selection = self.model_list.curselection()
        if not selection:
            return
        index = selection[0]
        del self.rotation_models[index]
        self._refresh_rotation_list(min(index, len(self.rotation_models) - 1) if self.rotation_models else None)

    def _add_files(self) -> None:
        paths = filedialog.askopenfilenames(
            parent=self.root, title="Chọn một hoặc nhiều file SRT",
            filetypes=(("SRT", "*.srt"), ("Text", "*.txt"), ("All files", "*.*")),
        )
        added = 0
        for raw_path in paths:
            path = Path(raw_path)
            key = str(path.resolve())
            if key in self.items:
                continue
            iid = str(len(self.items) + 1)
            try:
                source_text, _, _ = read_text_file(path)
                source_document = parse_document(path, source_text)
                line_count = len(source_text.splitlines())
                cue_count = len(source_document.cues)
                status = "Chờ dịch"
                error = ""
            except Exception as exc:
                source_text = ""
                source_document = None
                line_count = 0
                cue_count = 0
                status = "File lỗi"
                error = str(exc)
            self.items[key] = {
                "iid": iid, "path": path, "status": status, "document": None, "source_document": source_document,
                "source_text": source_text, "line_count": line_count, "cue_count": cue_count,
                "context": None, "translations": {}, "issues": [], "error": error,
            }
            self.file_tree.insert("", "end", iid=iid, values=(path.name, line_count, cue_count, status, "", "👁"))
            if error:
                self._append_log(f"LỖI ĐỌC FILE {path.name}: {error}")
            added += 1
        if added:
            self.status_var.set(f"Đã thêm {added} file SRT.")
            self._append_log(f"Đã thêm {added} file. Dòng = số dòng vật lý; cue = số phụ đề nhận diện được.")
            if not self.current_iid:
                self.file_tree.selection_set(next(iter(self.items.values()))["iid"])

    def _clear_files(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        self.items.clear()
        self.current_iid = None
        self.file_tree.delete(*self.file_tree.get_children())
        self.issue_tree.delete(*self.issue_tree.get_children())
        self.result_text.delete("1.0", "end")
        self.status_var.set("Đã xóa danh sách file.")

    def _selected_item(self) -> dict[str, Any] | None:
        selected = self.file_tree.selection()
        if not selected:
            return None
        return next((item for item in self.items.values() if item["iid"] == selected[0]), None)

    def _file_selected(self, _event: object = None) -> None:
        item = self._selected_item()
        if item:
            self.current_iid = item["iid"]
            self._display_item(item)

    def _file_tree_click(self, event: tk.Event) -> str | None:
        row = self.file_tree.identify_row(event.y)
        column = self.file_tree.identify_column(event.x)
        if row and column == "#6":
            self.file_tree.selection_set(row)
            item = self._item_by_iid(row)
            self._preview_input(item)
            return "break"
        return None

    def _file_tree_double_click(self, event: tk.Event) -> str | None:
        row = self.file_tree.identify_row(event.y)
        if not row or self.file_tree.identify_column(event.x) == "#6":
            return None
        self._preview_input(self._item_by_iid(row))
        return "break"

    def _preview_input(self, item: dict[str, Any]) -> None:
        source = str(item.get("source_text", ""))
        if not source:
            messagebox.showerror("Không xem được file", item.get("error") or "Không đọc được nội dung SRT.", parent=self.root)
            return
        window = tk.Toplevel(self.root)
        window.title(f"Xem nhanh SRT — {item['path'].name}")
        window.geometry("850x700")
        ttk.Label(
            window,
            text=f"{item.get('line_count', len(source.splitlines())):,} dòng · {item.get('cue_count', 0):,} cue · {item['path']}",
            padding=8,
        ).pack(anchor="w")
        preview = scrolledtext.ScrolledText(window, wrap="word")
        preview.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        preview.insert("1.0", source)
        preview.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _append_log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{stamp}] {message}\n")
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > 1200:
            self.log_text.delete("1.0", f"{line_count - 1000}.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _display_item(self, item: dict[str, Any]) -> None:
        self.result_text.delete("1.0", "end")
        self.issue_tree.delete(*self.issue_tree.get_children())
        document: SrtDocument | None = item.get("document")
        if not document:
            return
        rendered = document.render(item.get("translations", {}))
        self.result_text.insert("1.0", rendered)
        issues = item.get("issues", [])
        flagged_ids = {int(issue["cue_id"]) for issue in issues}
        cursor = 0
        for cue in document.cues:
            start = rendered.find(cue.timing, cursor)
            if start < 0:
                continue
            caption_start = start + len(cue.timing) + 1
            value = item.get("translations", {}).get(cue.ordinal, cue.source)
            caption_end = caption_start + len(value)
            if cue.ordinal in flagged_ids:
                self.result_text.tag_add("pronoun_issue", f"1.0+{caption_start}c", f"1.0+{caption_end}c")
            cursor = caption_end
        for index, issue in enumerate(issues):
            self.issue_tree.insert("", "end", iid=str(index), values=(
                "☑" if issue.get("selected", True) else "☐", issue.get("cue_number", issue["cue_id"]), issue.get("source", ""),
                issue.get("current_text", ""), issue.get("problem", ""), issue.get("suggested_text", ""),
                issue.get("confidence", ""),
            ))

    def _validate_config(self) -> dict[str, Any]:
        models = list(self.rotation_models)
        if not models:
            raise ValueError("Chọn ít nhất một model để dịch.")
        language = self.language_var.get().strip()
        if not language:
            raise ValueError("Chọn hoặc nhập ngôn ngữ đích.")
        flash_batch = int(self.flash_batch_var.get())
        lite_batch = int(self.lite_batch_var.get())
        flash_rpm = int(self.flash_rpm_var.get())
        lite_rpm = int(self.lite_rpm_var.get())
        workers = int(self.workers_var.get())
        if not 1 <= flash_batch <= 500 or not 1 <= lite_batch <= 300:
            raise ValueError("Flash batch cần 1–500 cue; Flash-Lite batch cần 1–300 cue.")
        if not 1 <= flash_rpm <= 60 or not 1 <= lite_rpm <= 60:
            raise ValueError("RPM cần nằm trong khoảng 1–60.")
        if not 1 <= workers <= 12:
            raise ValueError("Số batch song song cần nằm trong khoảng 1–12.")
        return {
            "api_key": self.api_key_var.get().strip(), "models": models, "language": language,
            "flash_batch": flash_batch, "lite_batch": lite_batch,
            "flash_rpm": flash_rpm, "lite_rpm": lite_rpm, "workers": workers,
        }

    def _start_translate(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        if not self.items:
            messagebox.showinfo("Chưa có file", "Thêm ít nhất một file SRT trước.", parent=self.root)
            return
        try:
            config = self._validate_config()
            if not config["api_key"]:
                raise ValueError("Chọn Gemini API key Free/Paid ở phía trên.")
            self._save_settings()
        except Exception as exc:
            messagebox.showerror("Chưa thể dịch", str(exc), parent=self.root)
            return
        self.cancel_event.clear()
        # Fresh limits every run: a model that hit RPM/quota last time gets another chance.
        self.rate_gate = ModelRateGate(self.cancel_event)
        self._set_busy(True)
        payload = []
        resume: dict[str, tuple[dict[int, str], dict[str, Any]]] = {}
        for key, item in self.items.items():
            if item.get("source_document") is None:
                self._append_log(f"BỎ QUA {item['path'].name}: {item.get('error') or 'không đọc được SRT'}")
                continue
            payload.append((key, item["path"], item["source_text"], item["source_document"]))
            # A file left half done by the last run (same language) continues where it stopped.
            if item.get("missing") and item.get("language") == config["language"] and item.get("translations"):
                resume[key] = (dict(item["translations"]), item.get("context") or {})
        config["resume"] = resume
        if not payload:
            self._set_busy(False)
            messagebox.showerror("Không có file hợp lệ", "Các file đã chọn đều không đọc được SRT.", parent=self.root)
            return
        self.worker = threading.Thread(target=self._translate_worker, args=(payload, config), daemon=True)
        self.worker.start()

    def _translate_worker(self, payload: list[tuple[str, Path, str, SrtDocument]], config: dict[str, Any]) -> None:
        try:
            documents: dict[str, SrtDocument] = {}
            contexts: dict[str, dict[str, Any]] = {}
            tasks: list[tuple[str, int, list[Any], int]] = []
            gate = self.rate_gate
            resume: dict[str, tuple[dict[int, str], dict[str, Any]]] = config.get("resume", {})
            translated_by_file: dict[str, dict[int, str]] = {key: {} for key, *_ in payload}
            results_lock = threading.Lock()
            model_cursor = 0
            # Context pass is deliberately completed for every file before any batch translation starts.
            for key, path, _source_text, document in payload:
                if self.cancel_event.is_set():
                    raise InterruptedError
                documents[key] = document
                done_before, old_context = resume.get(key, ({}, {}))
                translated_by_file[key].update(done_before)
                if done_before and old_context:
                    context = old_context
                    self.events.put(("status", f"Dịch tiếp {path.name}: còn {len(document.cues) - len(done_before)} cue chưa dịch."))
                else:
                    self.events.put(("status", f"Đang đọc và lấy context xưng hô: {path.name}"))
                    try:
                        context, _ = self._call_model_rotation(
                            config, gate, 0,
                            lambda client, _model, document=document: extract_context(client, document, config["language"]),
                            f"context {path.name}",
                        )
                    except InterruptedError:
                        raise
                    except Exception as exc:
                        # Translating without the pronoun notes beats not translating at all.
                        context = {"context": "", "pronoun_rules": [], "glossary": [], "uncertain": []}
                        self.events.put(("status", f"Không lấy được context {path.name} ({exc}); vẫn dịch, không có context."))
                contexts[key] = context
                self.events.put(("file_context", (key, document, len(document.cues))))
                todo = [cue for cue in document.cues if cue.ordinal not in done_before]
                cursor = 0
                batch_number = 1
                while cursor < len(todo):
                    model_index = model_cursor % len(config["models"])
                    model = config["models"][model_index]
                    size = model_batch_size(model, config["flash_batch"], config["lite_batch"])
                    cues = todo[cursor:cursor + size]
                    tasks.append((key, batch_number, list(cues), model_index))
                    cursor += len(cues)
                    batch_number += 1
                    model_cursor += 1
            total = len(tasks)
            total_cues = sum(len(document.cues) for document in documents.values())
            finished_cues = sum(len(done) for done in translated_by_file.values())
            self.events.put(("status", f"Đã lấy context cho {len(payload)} file; bắt đầu dịch {total_cues - finished_cues} cue trong {total} batch song song..."))

            def translate_task(task: tuple[str, int, list[Any], int]) -> tuple[str, int, int, int]:
                if self.cancel_event.is_set():
                    raise InterruptedError
                key, batch_number, cues, model_index = task
                name = documents[key].path.name

                def translate_with_candidate(client: GeminiJsonClient, model: str) -> int:
                    # Only the cues still missing: what an earlier model / try returned is kept.
                    batch_size = model_batch_size(model, config["flash_batch"], config["lite_batch"])
                    rpm = self._rpm(model, config)
                    for attempt in range(1, 4):
                        with results_lock:
                            remaining = [cue for cue in cues if cue.ordinal not in translated_by_file[key]]
                        if not remaining:
                            break
                        if attempt > 1:
                            self.events.put(("status", f"{name} batch {batch_number}: Gemini bỏ sót {len(remaining)} cue → hỏi lại lần {attempt}"))
                        pieces = chunk_cues(remaining, batch_size)
                        for piece_number, piece in enumerate(pieces, 1):
                            gate.acquire(model, rpm)
                            label = batch_number if len(pieces) == 1 and attempt == 1 else f"{batch_number}.{attempt}.{piece_number}"
                            part = translate_chunk(
                                client, piece, contexts[key], config["language"], name, label, allow_partial=True,
                            )
                            with results_lock:
                                translated_by_file[key].update(part)
                    with results_lock:
                        left = [cue.ordinal for cue in cues if cue.ordinal not in translated_by_file[key]]
                    if left:
                        raise RuntimeError(f"Thiếu bản dịch cho cue {', '.join(map(str, left[:12]))}.")
                    return len(cues)

                count, used_model_index = self._call_model_rotation(
                    config, gate, model_index, translate_with_candidate,
                    f"{name} batch {batch_number}", acquire=False,
                )
                return key, batch_number, count, used_model_index

            finished = 0
            with ThreadPoolExecutor(max_workers=config["workers"], thread_name_prefix="srt-translate") as pool:
                futures = {pool.submit(translate_task, task): task for task in tasks}
                for future in as_completed(futures):
                    if self.cancel_event.is_set():
                        for pending in futures:
                            pending.cancel()
                        raise InterruptedError
                    key, batch_number, cues, model_index = futures[future]
                    try:
                        result_key, _, count, used_model_index = future.result()
                        finished += 1
                        finished_cues += count
                        self.events.put(("status", f"Đã dịch {finished_cues}/{total_cues} cue · {finished}/{total} batch · {documents[result_key].path.name} · {config['models'][used_model_index]}"))
                    except InterruptedError:
                        raise
                    except Exception as exc:
                        self.events.put(("batch_error", (key, batch_number, str(exc))))
            failed_files = []
            for key, path, _source_text, _source_document in payload:
                if self.cancel_event.is_set():
                    raise InterruptedError
                document = documents[key]
                translated = dict(translated_by_file[key])
                missing = [cue.ordinal for cue in document.cues if cue.ordinal not in translated]
                if missing:
                    # Keep what was translated; pressing Dịch again only sends the missing cues.
                    failed_files.append(path.name)
                    self.events.put(("file_result", (key, {
                        "document": document, "context": contexts[key], "translations": translated,
                        "issues": [], "missing": len(missing), "language": config["language"],
                        "status": f"Thiếu {len(missing)} cue · bấm Dịch để dịch tiếp",
                    })))
                    continue
                self.events.put(("status", f"Đang gửi nguyên bản dịch để rà xưng hô: {path.name}"))
                status = "Đã rà xưng hô"
                try:
                    issues, _ = self._call_model_rotation(
                        config, gate, 0,
                        lambda client, _model, document=document, translated=translated, key=key: review_pronouns(
                            client, document, translated, contexts[key], config["language"]
                        ),
                        f"pronoun review {path.name}",
                    )
                except InterruptedError:
                    raise
                except Exception as exc:
                    # The translation is finished and must not be lost because the review failed.
                    issues = []
                    status = "Đã dịch · rà xưng hô lỗi (bấm Rà lại)"
                    self.events.put(("status", f"Rà xưng hô {path.name} lỗi: {exc}"))
                self.events.put(("file_result", (key, {
                    "document": document, "context": contexts[key], "translations": translated,
                    "issues": issues, "status": status, "language": config["language"], "missing": 0,
                })))
            if failed_files:
                self.events.put(("done", f"Còn file thiếu cue: {', '.join(failed_files)}. Phần đã dịch được giữ lại; bấm Dịch để dịch tiếp phần thiếu."))
            else:
                self.events.put(("done", f"Dịch và rà xong {len(payload)} file; đã đánh dấu xưng hô cần xem."))
        except InterruptedError:
            self.events.put(("stopped", None))
        except Exception as exc:
            traceback.print_exc()
            self.events.put(("error", str(exc)))
        finally:
            self.events.put(("busy", False))

    @staticmethod
    def _rpm(model: str, config: dict[str, Any]) -> int:
        return config["lite_rpm"] if "flash-lite" in model.lower() else config["flash_rpm"]

    # Longest total wait for per-minute limits on every model before one request gives up.
    MAX_RATE_WAIT = 15 * 60

    def _call_model_rotation(
        self,
        config: dict[str, Any],
        gate: ModelRateGate,
        start_index: int,
        operation: Any,
        label: str,
        *,
        acquire: bool = True,
    ) -> tuple[Any, int]:
        """Run `operation(client, model)` on the first usable model, starting at `start_index`.

        - per-minute limit (429): that model cools down for the time Gemini asks and the next
          model is tried; when every model is cooling down, wait for the first one, then retry;
        - daily quota used up: the model is dropped for this run;
        - any other error (after the client's own retries): next model, a few rounds in total.
        """
        models = config["models"]
        order = [(start_index + offset) % len(models) for offset in range(len(models))]
        errors: list[str] = []
        failures = 0
        max_failures = max(3, 2 * len(models))
        waited = 0.0
        while True:
            if self.cancel_event.is_set():
                raise InterruptedError
            live = [index for index in order if not gate.is_exhausted(models[index])]
            if not live:
                detail = "\n".join(errors[-len(models):])
                raise RuntimeError(f"Mọi model đã hết quota ngày ({label}).\n{detail}")
            ready = [index for index in live if gate.cooldown_left(models[index]) <= 0]
            if not ready:
                wait = min(gate.cooldown_left(models[index]) for index in live) + 0.5
                if waited + wait > self.MAX_RATE_WAIT:
                    detail = "\n".join(errors[-len(models):])
                    raise RuntimeError(f"Đã chờ RPM quá {self.MAX_RATE_WAIT // 60} phút ({label}).\n{detail}")
                self.events.put(("status", f"Mọi model đang tạm nghỉ (RPM hoặc vừa lỗi) → chờ {wait:.0f}s rồi thử lại ({label})"))
                if self.cancel_event.wait(wait):
                    raise InterruptedError
                waited += wait
                continue
            index = ready[0]
            model = models[index]
            try:
                if acquire:
                    gate.acquire(model, self._rpm(model, config))
                client = GeminiJsonClient(
                    config["api_key"], model, self._log, self.cancel_event, retry_quota=False
                )
                return operation(client, model), index
            except InterruptedError:
                raise
            except ModelLimitReached as exc:
                errors.append(f"{model}: {exc}")
                self.events.put(("status", f"{exc} → chuyển model kế tiếp ({label})"))
                continue
            except Exception as exc:
                errors.append(f"{model}: {exc}")
                kind = quota_kind(exc)
                if kind == "day":
                    gate.exhaust(model)
                    self.events.put(("status", f"{model} hết quota ngày → bỏ model này, chuyển model kế tiếp ({label})"))
                    continue
                if kind == "minute":
                    delay = retry_after(exc)
                    gate.cool_down(model, delay)
                    self.events.put(("status", f"{model} chạm RPM → nghỉ {delay:.0f}s, dùng model khác ({label})"))
                    continue
                failures += 1
                if failures >= max_failures:
                    raise RuntimeError(f"{label}: lỗi {failures} lần.\n" + "\n".join(errors[-3:])) from exc
                # Let the other models go first; this one comes back after a short pause.
                gate.cool_down(model, 10)
                order.remove(index)
                order.append(index)
                self.events.put(("status", f"{model} lỗi ({str(exc)[:140]}) → thử model khác, lần {failures}/{max_failures} ({label})"))

    def _start_review(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        item = self._selected_item()
        if not item or not item.get("document"):
            messagebox.showinfo("Chưa có bản dịch", "Chọn file đã dịch trước.", parent=self.root)
            return
        config = self._basic_config()
        if not config:
            return
        self._set_busy(True)
        self.cancel_event.clear()
        self.rate_gate = ModelRateGate(self.cancel_event)
        self.worker = threading.Thread(target=self._review_worker, args=(item["iid"], config), daemon=True)
        self.worker.start()

    def _review_worker(self, iid: str, config: dict[str, Any]) -> None:
        try:
            item = self._item_by_iid(iid)
            doc = item["document"]
            config["language"] = item.get("language", config["language"])
            self.events.put(("status", f"Đang rà toàn bộ bản dịch {doc.path.name}..."))
            issues, _ = self._call_model_rotation(
                config, self.rate_gate, 0,
                lambda client, _model: review_pronouns(client, doc, item["translations"], item["context"], config["language"]),
                f"pronoun review {doc.path.name}",
            )
            self.events.put(("review_result", (iid, issues)))
        except InterruptedError:
            self.events.put(("stopped", None))
        except Exception as exc:
            self.events.put(("error", str(exc)))
        finally:
            self.events.put(("busy", False))

    def _basic_config(self) -> dict[str, Any] | None:
        try:
            config = self._validate_config()
            if not config["api_key"]:
                raise ValueError("Chọn Gemini API key Free/Paid ở phía trên.")
            self._save_settings()
            return config
        except Exception as exc:
            messagebox.showerror("Gemini", str(exc), parent=self.root)
            return None

    def _start_fix(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        item = self._selected_item()
        if not item:
            return
        selected = [issue for issue in item.get("issues", []) if issue.get("selected", True)]
        if not selected:
            messagebox.showinfo("Chưa chọn lỗi", "Đánh dấu ít nhất một dòng xưng hô để sửa.", parent=self.root)
            return
        config = self._basic_config()
        if not config:
            return
        prompt = self.fix_prompt.get("1.0", "end-1c").strip()
        self._set_busy(True)
        self.cancel_event.clear()
        self.rate_gate = ModelRateGate(self.cancel_event)
        self.worker = threading.Thread(target=self._fix_worker, args=(item["iid"], selected, prompt, config), daemon=True)
        self.worker.start()

    def _fix_worker(self, iid: str, issues: list[dict[str, Any]], prompt: str, config: dict[str, Any]) -> None:
        try:
            item = self._item_by_iid(iid)
            config["language"] = item.get("language", config["language"])
            self.events.put(("status", f"Đang sửa xưng hô {len(issues)} cue..."))
            fixes, _ = self._call_model_rotation(
                config, self.rate_gate, 0,
                lambda client, _model: fix_pronouns(client, issues, item["context"], config["language"], prompt),
                "fix selected pronouns",
            )
            self.events.put(("fix_result", (iid, fixes)))
        except InterruptedError:
            self.events.put(("stopped", None))
        except Exception as exc:
            self.events.put(("error", str(exc)))
        finally:
            self.events.put(("busy", False))

    def _item_by_iid(self, iid: str) -> dict[str, Any]:
        return next(item for item in self.items.values() if item["iid"] == iid)

    def _toggle_issue(self, event: tk.Event) -> None:
        row = self.issue_tree.identify_row(event.y)
        item = self._selected_item()
        if not row or not item:
            return
        issue = item["issues"][int(row)]
        issue["selected"] = not issue.get("selected", True)
        self.issue_tree.set(row, "selected", "☑" if issue["selected"] else "☐")

    def _flush_events(self) -> None:
        if self.closed:
            return
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                self.status_var.set(str(payload))
                self._append_log(str(payload))
            elif kind == "file_context":
                key, document, count = payload
                item = self.items[key]
                item["document"] = document
                item["status"] = "Đã lấy context"
                self.file_tree.set(item["iid"], "status", item["status"])
                self.file_tree.set(item["iid"], "cues", str(count))
            elif kind == "file_result":
                key, result = payload
                item = self.items[key]
                item.update(result)
                self.file_tree.set(item["iid"], "status", result["status"])
                self.file_tree.set(item["iid"], "issues", str(len(result["issues"])))
                if self.current_iid == item["iid"]:
                    self._display_item(item)
            elif kind == "file_failed":
                key, error = payload
                item = self.items[key]
                item["status"] = "Lỗi dịch"
                item["error"] = error
                self.file_tree.set(item["iid"], "status", "Lỗi dịch")
                self._append_log(f"LỖI FILE {item['path'].name}: {error}")
            elif kind == "batch_error":
                key, batch, error = payload
                self._append_log(f"LỖI BATCH {batch} · {self.items[key]['path'].name}: {error}")
            elif kind == "review_result":
                iid, issues = payload
                item = self._item_by_iid(iid)
                item["issues"] = issues
                item["status"] = "Đã rà xưng hô"
                self.file_tree.set(iid, "status", item["status"])
                self.file_tree.set(iid, "issues", str(len(issues)))
                if self.current_iid == iid:
                    self._display_item(item)
            elif kind == "fix_result":
                iid, fixes = payload
                item = self._item_by_iid(iid)
                item["translations"].update(fixes)
                fixed = set(fixes)
                item["issues"] = [issue for issue in item["issues"] if int(issue["cue_id"]) not in fixed]
                item["status"] = "Đã sửa xưng hô"
                self.file_tree.set(iid, "status", item["status"])
                self.file_tree.set(iid, "issues", str(len(item["issues"])))
                self._display_item(item)
                self.status_var.set(f"Gemini đã sửa {len(fixes)} cue; xem lại rồi lưu file.")
            elif kind == "done":
                self.status_var.set(str(payload))
                self._append_log(str(payload))
            elif kind == "stopped":
                self.status_var.set("Đã dừng.")
                self._append_log("Đã dừng theo yêu cầu.")
            elif kind == "error":
                self.status_var.set("Có lỗi khi gọi Gemini.")
                self._append_log(f"LỖI: {payload}")
                messagebox.showerror("Gemini lỗi", str(payload), parent=self.root)
            elif kind == "busy":
                self._set_busy(bool(payload))
        self.root.after(120, self._flush_events)

    def _save_current(self) -> None:
        item = self._selected_item()
        if not item or not item.get("document") or not item.get("translations"):
            messagebox.showinfo("Chưa có bản dịch", "Chọn file đã dịch trước.", parent=self.root)
            return
        target = self._target_slug(item.get("language"))
        output = item["path"].with_name(f"{item['path'].stem}_{target}.srt")
        self._write_output(item, output)

    def _save_all(self) -> None:
        processed = [item for item in self.items.values() if item.get("document") and item.get("translations")]
        partial = [item for item in processed if item.get("missing")]
        if partial and not messagebox.askyesno(
            "Bản dịch chưa đủ",
            f"{len(partial)} file còn cue chưa dịch (đang giữ câu gốc). Vẫn lưu các file đó?",
            parent=self.root,
        ):
            processed = [item for item in processed if not item.get("missing")]
        if not processed:
            messagebox.showinfo("Chưa có bản dịch", "Chưa có file nào được dịch.", parent=self.root)
            return
        existing = [item["path"].with_name(f"{item['path'].stem}_{self._target_slug(item.get('language'))}.srt") for item in processed]
        existing = [path for path in existing if path.exists()]
        if existing and not messagebox.askyesno(
            "Ghi đè bản dịch", f"{len(existing)} file bản dịch đã tồn tại. Ghi đè các file này?", parent=self.root
        ):
            return
        saved = 0
        for item in processed:
            output = item["path"].with_name(f"{item['path'].stem}_{self._target_slug(item.get('language'))}.srt")
            saved += int(self._write_output(item, output, quiet=True))
        self.status_var.set(f"Đã lưu {saved} file bản dịch cạnh các file nguồn.")

    def _target_slug(self, value: str | None = None) -> str:
        language = (value or self.language_var.get()).strip()
        if language in LANGUAGES:
            return LANGUAGES[language]
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", language).strip("_").lower()
        return slug[:24] or "translated"

    def _write_output(self, item: dict[str, Any], output: Path, quiet: bool = False) -> bool:
        if item.get("missing") and not quiet and not messagebox.askyesno(
            "Bản dịch chưa đủ",
            f"Còn {item['missing']} cue chưa dịch (đang giữ câu gốc). Vẫn lưu?\nBấm Dịch để dịch tiếp phần thiếu.",
            parent=self.root,
        ):
            return False
        try:
            if output.exists() and not quiet:
                if not messagebox.askyesno("Ghi đè bản dịch", f"File đã tồn tại. Ghi đè?\n{output}", parent=self.root):
                    return False
            output.write_text(item["document"].render(item["translations"]), encoding="utf-8-sig")
            item["output_path"] = output
            if not quiet:
                self.status_var.set(f"Đã lưu: {output}")
            return True
        except OSError as exc:
            if not quiet:
                messagebox.showerror("Không lưu được", str(exc), parent=self.root)
            return False

    def _set_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        for button in (self.translate_button, self.review_button, self.fix_button, self.add_button, self.clear_button):
            button.configure(state=state)
        self.stop_button.configure(state="normal" if busy else "disabled")

    def _log(self, message: str) -> None:
        self.events.put(("status", message))

    def _stop(self) -> None:
        self.cancel_event.set()
        self.status_var.set("Đang dừng sau request Gemini hiện tại...")

    def _on_close(self) -> None:
        self.closed = True
        self.cancel_event.set()
        try:
            self._save_settings()
        except Exception:
            pass
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    SrtTranslationWindow(root)
    root.mainloop()

