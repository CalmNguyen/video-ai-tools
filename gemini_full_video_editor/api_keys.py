"""Shared Gemini API key store for every tool: several keys, each with a note
(e.g. "Free", "Paid"), picked from a dropdown. Gemini calls switch to the next key
marked as fallback when the current one runs out of quota.

Keys live in api_keys.json next to the tools (gitignored).
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk


STORE_PATH = Path(__file__).resolve().parents[1] / "api_keys.json"
_lock = threading.Lock()


@dataclass
class ApiKey:
    provider: str
    note: str
    key: str
    # Used automatically when another key of the same service hits its quota.
    fallback: bool = True

    def label(self) -> str:
        tail = self.key[-4:] if len(self.key) >= 8 else "****"
        return f"{self.note or 'Không ghi chú'} (…{tail})"


def load_keys() -> list[ApiKey]:
    with _lock:
        try:
            raw = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    items = raw.get("keys", []) if isinstance(raw, dict) else []
    keys = []
    for item in items:
        if isinstance(item, dict) and str(item.get("key", "")).strip():
            keys.append(
                ApiKey(
                    str(item.get("provider", "gemini")),
                    str(item.get("note", "")),
                    str(item["key"]).strip(),
                    bool(item.get("fallback", True)),
                )
            )
    return keys


def save_keys(keys: list[ApiKey]) -> None:
    payload = {
        "keys": [
            {"provider": k.provider, "note": k.note, "key": k.key, "fallback": k.fallback} for k in keys
        ]
    }
    with _lock:
        temp = STORE_PATH.with_name(STORE_PATH.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(STORE_PATH)


def keys_for(provider: str) -> list[ApiKey]:
    return [k for k in load_keys() if k.provider == provider]


def ensure_key(provider: str, key: str, note: str) -> None:
    """Keep a key typed/saved before the store existed, so nothing is lost."""
    key = key.strip()
    if not key:
        return
    keys = load_keys()
    if any(k.provider == provider and k.key == key for k in keys):
        return
    keys.append(ApiKey(provider, note, key))
    save_keys(keys)


def note_for(provider: str, key: str) -> str:
    match = next((k for k in keys_for(provider) if k.key == key.strip()), None)
    return match.label() if match else "key …" + key.strip()[-4:]


def next_fallback(provider: str, tried: set[str]) -> str | None:
    """The first fallback key (in list order) not tried yet in this request."""
    for k in keys_for(provider):
        if k.fallback and k.key not in tried:
            return k.key
    return None


def is_quota_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(m in message for m in ("429", "resource_exhausted", "resource exhausted", "quota"))


# ---------- UI ----------
_pickers: list["KeyPicker"] = []


class KeyPicker(ttk.Frame):
    """Drop-in for an API-key Entry: the StringVar still holds the real key."""

    def __init__(self, parent: tk.Misc, variable: tk.StringVar, provider: str = "gemini", width: int = 34):
        super().__init__(parent)
        self.variable = variable
        self.provider = provider
        self.keys: list[ApiKey] = []
        self.display = tk.StringVar()
        self.combo = ttk.Combobox(
            self, textvariable=self.display, state="readonly", width=width, postcommand=self.reload
        )
        self.combo.pack(side="left", fill="x", expand=True)
        self.combo.bind("<<ComboboxSelected>>", self._on_pick)
        ttk.Button(self, text="Quản lý key...", command=self._manage).pack(side="left", padx=(4, 0))
        variable.trace_add("write", lambda *_: self._sync())
        _pickers.append(self)
        self.reload()

    def reload(self) -> None:
        self.keys = keys_for(self.provider)
        self.combo.configure(values=[k.label() for k in self.keys])
        self._sync()

    def _sync(self) -> None:
        value = self.variable.get().strip()
        if value and not any(k.key == value for k in self.keys):
            ensure_key(self.provider, value, "Key đã nhập trước đây")
            self.keys = keys_for(self.provider)
            self.combo.configure(values=[k.label() for k in self.keys])
        if not value and self.keys:
            # Nothing chosen yet: take the first key (top of the list = preferred).
            self.variable.set(self.keys[0].key)
            return
        match = next((k for k in self.keys if k.key == value), None)
        self.display.set(match.label() if match else "")

    def _on_pick(self, _event: object = None) -> None:
        index = self.combo.current()
        if 0 <= index < len(self.keys):
            self.variable.set(self.keys[index].key)

    def _manage(self) -> None:
        KeyManager(self.winfo_toplevel(), self.provider)


def refresh_pickers() -> None:
    for picker in list(_pickers):
        try:
            if picker.winfo_exists():
                picker.reload()
            else:
                _pickers.remove(picker)
        except tk.TclError:
            _pickers.remove(picker)


class KeyManager:
    def __init__(self, parent: tk.Misc, provider: str = "gemini"):
        self.window = tk.Toplevel(parent)
        self.window.title("Quản lý fal.ai API key" if provider == "fal" else "Quản lý Gemini API key")
        self.window.geometry("700x440")
        self.window.transient(parent)
        self.provider = provider
        # Keys of other services (if any) are kept untouched when saving.
        self.others = [k for k in load_keys() if k.provider != provider]
        self.keys = [k for k in load_keys() if k.provider == provider]
        self.note_var = tk.StringVar()
        self.key_var = tk.StringVar()
        self.fallback_var = tk.BooleanVar(value=True)
        self.show_var = tk.BooleanVar(value=False)

        main = ttk.Frame(self.window, padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(main, columns=("note", "key", "fallback"), show="headings", height=8)
        for column, title, width in (
            ("note", "Ghi chú", 260),
            ("key", "Key", 200),
            ("fallback", "Tự chuyển khi hết quota", 160),
        ):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column == "note")
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        side = ttk.Frame(main)
        side.grid(row=0, column=1, sticky="ns", padx=(8, 0))
        ttk.Button(side, text="Lên", command=lambda: self._move(-1)).pack(fill="x")
        ttk.Button(side, text="Xuống", command=lambda: self._move(1)).pack(fill="x", pady=(4, 0))
        ttk.Button(side, text="Xóa", command=self._delete).pack(fill="x", pady=(12, 0))

        form = ttk.LabelFrame(main, text="Thêm / sửa key", padding=6)
        form.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="Ghi chú").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(form, textvariable=self.note_var).grid(row=1, column=1, sticky="ew", pady=(4, 0))
        ttk.Label(form, text="Key").grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.key_entry = ttk.Entry(form, textvariable=self.key_var, show="*")
        self.key_entry.grid(row=2, column=1, sticky="ew", pady=(4, 0))
        ttk.Checkbutton(form, text="Hiện", variable=self.show_var, command=self._toggle_show).grid(
            row=2, column=2, padx=(6, 0), pady=(4, 0)
        )
        ttk.Checkbutton(
            form, text="Tự chuyển sang key này khi key đang dùng hết quota", variable=self.fallback_var
        ).grid(row=3, column=1, sticky="w", pady=(4, 0))
        buttons = ttk.Frame(form)
        buttons.grid(row=4, column=1, sticky="w", pady=(6, 0))
        ttk.Button(buttons, text="Thêm key mới", command=self._add).pack(side="left")
        ttk.Button(buttons, text="Lưu thay đổi cho dòng chọn", command=self._update).pack(side="left", padx=(6, 0))
        ttk.Label(
            main,
            text="Thứ tự trong danh sách = thứ tự ưu tiên khi tự chuyển (để key Free lên trên, Paid ở dưới). "
            "Key lưu trong api_keys.json (không đưa lên git).",
            foreground="#666",
            wraplength=720,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self._refresh()

    def _refresh(self, select: int | None = None) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, key in enumerate(self.keys):
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                values=(key.note, "…" + key.key[-6:], "Có" if key.fallback else "Không"),
            )
        if select is not None and 0 <= select < len(self.keys):
            self.tree.selection_set(str(select))

    def _save(self, select: int | None = None) -> None:
        save_keys(self.others + self.keys)
        self._refresh(select)
        refresh_pickers()

    def _selected(self) -> int | None:
        selection = self.tree.selection()
        return int(selection[0]) if selection else None

    def _on_select(self, _event: object = None) -> None:
        index = self._selected()
        if index is None:
            return
        key = self.keys[index]
        self.note_var.set(key.note)
        self.key_var.set(key.key)
        self.fallback_var.set(key.fallback)

    def _toggle_show(self) -> None:
        self.key_entry.configure(show="" if self.show_var.get() else "*")

    def _form(self) -> ApiKey | None:
        key = self.key_var.get().strip()
        if not key:
            messagebox.showerror("Thiếu key", "Dán API key vào ô Key.", parent=self.window)
            return None
        return ApiKey(self.provider, self.note_var.get().strip(), key, self.fallback_var.get())

    def _add(self) -> None:
        item = self._form()
        if item is None:
            return
        if any(k.key == item.key for k in self.keys):
            messagebox.showinfo("Đã có", "Key này đã có trong danh sách.", parent=self.window)
            return
        self.keys.append(item)
        self._save(len(self.keys) - 1)

    def _update(self) -> None:
        index = self._selected()
        item = self._form()
        if index is None or item is None:
            return
        self.keys[index] = item
        self._save(index)

    def _delete(self) -> None:
        index = self._selected()
        if index is None:
            return
        if messagebox.askyesno("Xóa key", f"Xóa key \"{self.keys[index].label()}\"?", parent=self.window):
            self.keys.pop(index)
            self._save()

    def _move(self, delta: int) -> None:
        index = self._selected()
        if index is None or not 0 <= index + delta < len(self.keys):
            return
        self.keys[index], self.keys[index + delta] = self.keys[index + delta], self.keys[index]
        self._save(index + delta)

