"""Shared TTS For Free voice list for every tool: each voice id / v1: token gets a language
and a note (e.g. "Tiếng Việt — Nữ miền Bắc, đọc tin tức"), picked from a dropdown.

Voices live in voices.local.json next to the tools (gitignored). Voices typed or used before
the list existed are added automatically with an empty note, so nothing is lost.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import tkinter as tk
from tkinter import messagebox, ttk


STORE_PATH = Path(__file__).resolve().parents[1] / "voices.local.json"
NO_LANGUAGE = "Chưa rõ ngôn ngữ"
LANGUAGES = (
    "Tiếng Việt",
    "English",
    "Español",
    "Português",
    "Français",
    "Deutsch",
    "Italiano",
    "Bahasa Indonesia",
    "ไทย",
    "日本語",
    "한국어",
    "中文",
    "हिन्दी",
    "العربية",
    "Русский",
    "Türkçe",
    NO_LANGUAGE,
)
_lock = threading.Lock()


@dataclass
class Voice:
    voice: str
    language: str = NO_LANGUAGE
    note: str = ""

    def label(self) -> str:
        tail = self.voice[-6:] if len(self.voice) > 10 else self.voice
        return f"[{self.language or NO_LANGUAGE}] {self.note or 'Chưa ghi chú'} (…{tail})"


def load_voices() -> list[Voice]:
    with _lock:
        try:
            raw = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    items = raw.get("voices", []) if isinstance(raw, dict) else []
    return [
        Voice(str(i["voice"]).strip(), str(i.get("language", "")) or NO_LANGUAGE, str(i.get("note", "")))
        for i in items
        if isinstance(i, dict) and str(i.get("voice", "")).strip()
    ]


def save_voices(voices: list[Voice]) -> None:
    payload = {"voices": [{"voice": v.voice, "language": v.language, "note": v.note} for v in voices]}
    with _lock:
        temp = STORE_PATH.with_name(STORE_PATH.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(STORE_PATH)


def ensure_voices(values: Iterable[str]) -> None:
    """Keep voices used before the list existed (no note yet)."""
    voices = load_voices()
    known = {v.voice for v in voices}
    added = [Voice(value.strip()) for value in dict.fromkeys(values) if value.strip() and value.strip() not in known]
    if added:
        save_voices(voices + added)


def sorted_voices() -> list[Voice]:
    """Grouped by language (list order of LANGUAGES), then the user's own order."""
    order = {name: index for index, name in enumerate(LANGUAGES)}
    voices = load_voices()
    return sorted(voices, key=lambda v: (order.get(v.language, len(LANGUAGES) - 1), voices.index(v)))


# ---------- UI ----------
_pickers: list["VoicePicker"] = []


class VoicePicker(ttk.Frame):
    """Drop-in for the voice Entry: the StringVar still holds the real voice id / token."""

    def __init__(self, parent: tk.Misc, variable: tk.StringVar, width: int = 46):
        super().__init__(parent)
        self.variable = variable
        self.voices: list[Voice] = []
        self.display = tk.StringVar()
        self.combo = ttk.Combobox(
            self, textvariable=self.display, state="readonly", width=width, postcommand=self.reload
        )
        self.combo.pack(side="left", fill="x", expand=True)
        self.combo.bind("<<ComboboxSelected>>", self._on_pick)
        ttk.Button(self, text="Quản lý giọng...", command=self._manage).pack(side="left", padx=(4, 0))
        variable.trace_add("write", lambda *_: self._sync(add=True))
        _pickers.append(self)
        self.reload()
        self._sync(add=True)

    def reload(self) -> None:
        self.voices = sorted_voices()
        self.combo.configure(values=[v.label() for v in self.voices])
        self._sync()

    def _sync(self, add: bool = False) -> None:
        """add=True when the voice was just typed/loaded: remember it (a reload after
        deleting it in the manager must not bring it back)."""
        value = self.variable.get().strip()
        if add and value and not any(v.voice == value for v in self.voices):
            ensure_voices([value])
            self.voices = sorted_voices()
            self.combo.configure(values=[v.label() for v in self.voices])
        match = next((v for v in self.voices if v.voice == value), None)
        self.display.set(match.label() if match else "")

    def _on_pick(self, _event: object = None) -> None:
        index = self.combo.current()
        if 0 <= index < len(self.voices):
            self.variable.set(self.voices[index].voice)

    def _manage(self) -> None:
        VoiceManager(self.winfo_toplevel(), self.variable)


def refresh_pickers() -> None:
    for picker in list(_pickers):
        try:
            if picker.winfo_exists():
                picker.reload()
            else:
                _pickers.remove(picker)
        except tk.TclError:
            _pickers.remove(picker)


class VoiceManager:
    def __init__(self, parent: tk.Misc, variable: tk.StringVar | None = None):
        self.window = tk.Toplevel(parent)
        self.window.title("Quản lý giọng TTS For Free")
        self.window.geometry("820x520")
        self.window.transient(parent)
        self.variable = variable
        self.voices = load_voices()
        self.language_var = tk.StringVar(value=LANGUAGES[0])
        self.note_var = tk.StringVar()
        self.voice_var = tk.StringVar()

        main = ttk.Frame(self.window, padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(main, columns=("language", "note", "voice"), show="headings", height=10)
        for column, title, width in (
            ("language", "Ngôn ngữ", 130),
            ("note", "Ghi chú", 320),
            ("voice", "Voice id / token", 260),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column == "note")
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _e: self._use())
        side = ttk.Frame(main)
        side.grid(row=0, column=1, sticky="ns", padx=(8, 0))
        ttk.Button(side, text="Dùng giọng này", command=self._use).pack(fill="x")
        ttk.Button(side, text="Lên", command=lambda: self._move(-1)).pack(fill="x", pady=(12, 0))
        ttk.Button(side, text="Xuống", command=lambda: self._move(1)).pack(fill="x", pady=(4, 0))
        ttk.Button(side, text="Xóa", command=self._delete).pack(fill="x", pady=(12, 0))

        form = ttk.LabelFrame(main, text="Thêm / sửa giọng", padding=6)
        form.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="Ngôn ngữ").grid(row=0, column=0, sticky="w")
        # Editable: pick from the list or type another language.
        ttk.Combobox(form, textvariable=self.language_var, values=LANGUAGES, width=24).grid(
            row=0, column=1, sticky="w"
        )
        ttk.Label(form, text="Ghi chú").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(form, textvariable=self.note_var).grid(row=1, column=1, sticky="ew", pady=(4, 0))
        ttk.Label(form, text="Voice").grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(form, textvariable=self.voice_var).grid(row=2, column=1, sticky="ew", pady=(4, 0))
        buttons = ttk.Frame(form)
        buttons.grid(row=3, column=1, sticky="w", pady=(6, 0))
        ttk.Button(buttons, text="Thêm giọng mới", command=self._add).pack(side="left")
        ttk.Button(buttons, text="Lưu thay đổi cho dòng chọn", command=self._update).pack(side="left", padx=(6, 0))
        ttk.Label(
            main,
            text="Ghi chú gợi ý: giới tính, vùng miền, kiểu đọc, dùng cho kênh nào (vd: Nữ miền Bắc - đọc tin, kênh TTS VN). "
            "Danh sách dùng chung cho mọi tool, lưu trong voices.local.json.",
            foreground="#666",
            wraplength=780,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self._refresh()
        current = variable.get().strip() if variable else ""
        index = next((i for i, v in enumerate(self.voices) if v.voice == current), None)
        if index is not None:
            self.tree.selection_set(str(index))
            self.tree.see(str(index))

    def _refresh(self, select: int | None = None) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, voice in enumerate(self.voices):
            self.tree.insert(
                "", "end", iid=str(index), values=(voice.language, voice.note or "Chưa ghi chú", voice.voice)
            )
        if select is not None and 0 <= select < len(self.voices):
            self.tree.selection_set(str(select))

    def _save(self, select: int | None = None) -> None:
        save_voices(self.voices)
        self._refresh(select)
        refresh_pickers()

    def _selected(self) -> int | None:
        selection = self.tree.selection()
        return int(selection[0]) if selection else None

    def _on_select(self, _event: object = None) -> None:
        index = self._selected()
        if index is None:
            return
        voice = self.voices[index]
        self.language_var.set(voice.language)
        self.note_var.set(voice.note)
        self.voice_var.set(voice.voice)

    def _form(self) -> Voice | None:
        value = self.voice_var.get().strip()
        if not value:
            messagebox.showerror("Thiếu voice", "Dán voice id hoặc token v1:... vào ô Voice.", parent=self.window)
            return None
        return Voice(value, self.language_var.get().strip() or NO_LANGUAGE, self.note_var.get().strip())

    def _add(self) -> None:
        voice = self._form()
        if voice is None:
            return
        if any(v.voice == voice.voice for v in self.voices):
            messagebox.showinfo("Đã có", "Giọng này đã có trong danh sách (chọn dòng đó để sửa).", parent=self.window)
            return
        self.voices.append(voice)
        self._save(len(self.voices) - 1)

    def _update(self) -> None:
        index = self._selected()
        voice = self._form()
        if index is None or voice is None:
            return
        self.voices[index] = voice
        self._save(index)

    def _use(self) -> None:
        index = self._selected()
        if index is not None and self.variable is not None:
            self.variable.set(self.voices[index].voice)
            self.window.destroy()

    def _delete(self) -> None:
        index = self._selected()
        if index is None:
            return
        if messagebox.askyesno("Xóa giọng", f"Xóa \"{self.voices[index].label()}\"?", parent=self.window):
            self.voices.pop(index)
            self._save()

    def _move(self, delta: int) -> None:
        index = self._selected()
        if index is None or not 0 <= index + delta < len(self.voices):
            return
        self.voices[index], self.voices[index + delta] = self.voices[index + delta], self.voices[index]
        self._save(index + delta)
