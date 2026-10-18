"""Vietnamese / English UI for every tkinter tool, without touching the tools' logic.

The source code keeps its Vietnamese strings. When English is chosen, text is translated
at the moment it is shown: widget `text` options (buttons, labels, frames, checkboxes),
Treeview headings and cells, Notebook tabs, window titles, message boxes, file dialog
titles, Label textvariables (status lines) and Combobox choices. The values the code
works with (StringVars, Combobox selections) stay Vietnamese, so comparisons keep working.

The language is picked in the launcher and saved in videoai_ui.settings.json; the
VIDEOAI_LANG environment variable (vi / en) overrides it.
"""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk


SETTINGS_PATH = Path(__file__).resolve().parents[1] / "videoai_ui.settings.json"
LANG_VI = "vi"
LANG_EN = "en"
LANGUAGES = {LANG_VI: "Tiếng Việt", LANG_EN: "English"}
_PLACEHOLDER = re.compile(r"\{[A-Za-z_]*\}")
_state = {"language": None, "installed": False}


# ---------- language ----------
def current_language() -> str:
    if _state["language"] is None:
        env = os.environ.get("VIDEOAI_LANG", "").strip().lower()
        if env in LANGUAGES:
            _state["language"] = env
        else:
            try:
                data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                _state["language"] = data.get("language") if data.get("language") in LANGUAGES else LANG_VI
            except (OSError, ValueError, AttributeError):
                _state["language"] = LANG_VI
    return str(_state["language"])


def set_language(language: str, save: bool = True) -> None:
    _state["language"] = language if language in LANGUAGES else LANG_VI
    os.environ["VIDEOAI_LANG"] = _state["language"]
    if save:
        SETTINGS_PATH.write_text(json.dumps({"language": _state["language"]}, indent=2), encoding="utf-8")


def english() -> bool:
    return current_language() == LANG_EN


# ---------- translation ----------
@lru_cache(maxsize=1)
def _tables() -> tuple[dict[str, str], list[tuple[int, re.Pattern[str], str]], list[str]]:
    from .i18n_en import EN

    exact: dict[str, str] = {}
    templates: list[tuple[int, re.Pattern[str], str]] = []
    for source, target in EN.items():
        if _PLACEHOLDER.search(source):
            pieces = _PLACEHOLDER.split(source)
            pattern = "(.*?)".join(re.escape(piece) for piece in pieces)
            static = sum(len(piece.strip()) for piece in pieces)
            templates.append((static, re.compile(f"^{pattern}$", re.DOTALL), target))
        else:
            exact[source] = target
    templates.sort(key=lambda item: -item[0])
    # Sentences that other text gets appended to ("Xong queue." + " 2 video lỗi..."),
    # longest first. Short words are left out so a file name like "short_01" stays as is.
    prefixes = sorted((key for key in exact if len(key) >= 6), key=len, reverse=True)
    return exact, templates, prefixes


def _fill(target: str, groups: tuple[str, ...]) -> str:
    values = [translate(group) for group in groups]
    if re.search(r"\{\d+\}", target):
        return target.format(*values)
    parts = re.split(r"\{[A-Za-z_]*\}", target)
    out = parts[0]
    for index, part in enumerate(parts[1:]):
        out += (values[index] if index < len(values) else "") + part
    return out


def translate(text: Any, depth: int = 0) -> Any:
    if not isinstance(text, str) or not text.strip() or not english() or depth > 6:
        return text
    exact, templates, prefixes = _tables()
    if text in exact:
        return exact[text]
    stripped = text.strip()
    if stripped != text and stripped in exact:
        return text.replace(stripped, exact[stripped])
    template = next(
        ((static, match, target) for static, pattern, target in templates if (match := pattern.match(text))),
        None,
    )
    prefix = next(
        (
            key
            for key in prefixes
            if text.startswith(key)
            and len(text) > len(key)
            # Only at a word boundary: the appended part starts with a space or punctuation.
            and (key[-1] in " :.\n)" or text[len(key)] in " \n:.,;(")
        ),
        None,
    )
    # The more specific match wins: "Xong queue." + rest beats the template "Xong {} {}.{}".
    if prefix and (template is None or len(prefix.strip()) > template[0]):
        return exact[prefix] + translate(text[len(prefix):], depth + 1)
    if template:
        return _fill(template[2], template[1].groups())
    if "\n" in text:
        return "\n".join(translate(line, depth + 1) for line in text.split("\n"))
    return text


tr = translate


# ---------- tkinter hooks ----------
def _translate_options(options: dict[str, Any]) -> dict[str, Any]:
    if "text" in options and isinstance(options["text"], str):
        options = dict(options, text=translate(options["text"]))
    if "values" in options and isinstance(options["values"], (list, tuple)):
        options = dict(options, values=tuple(translate(value) for value in options["values"]))
    return options


def _shadow_label_var(widget: Any, var: tk.Variable) -> tk.StringVar:
    """Show a translated copy of a status variable; the original stays untouched."""
    shadow = tk.StringVar(master=widget)

    def update(*_args: Any) -> None:
        try:
            shadow.set(translate(var.get()))
        except tk.TclError:
            pass

    var.trace_add("write", update)
    update()
    widget._i18n_shadow = shadow  # keep it alive
    return shadow


def _combo_proxy(widget: Any, var: tk.Variable | None, values: Any) -> tuple[tk.StringVar | None, Any]:
    """Combobox shows translated choices; picking one writes the original value."""
    mapping = getattr(widget, "_i18n_map", {})
    if values is not None:
        originals = [str(value) for value in (values if isinstance(values, (list, tuple)) else [values])]
        mapping = {translate(value): value for value in originals}
        widget._i18n_map = mapping
        values = tuple(mapping)
    if var is None:
        return None, values
    shadow = tk.StringVar(master=widget)
    busy = {"on": False}

    def to_shadow(*_args: Any) -> None:
        if busy["on"]:
            return
        busy["on"] = True
        try:
            shadow.set(translate(var.get()))
        except tk.TclError:
            pass
        finally:
            busy["on"] = False

    def to_original(*_args: Any) -> None:
        if busy["on"]:
            return
        busy["on"] = True
        try:
            shown = shadow.get()
            var.set(getattr(widget, "_i18n_map", {}).get(shown, shown))
        except tk.TclError:
            pass
        finally:
            busy["on"] = False

    var.trace_add("write", to_shadow)
    shadow.trace_add("write", to_original)
    to_shadow()
    widget._i18n_shadow = shadow
    return shadow, values


def install() -> None:
    """Patch tkinter once per process. The patches do nothing while Vietnamese is chosen."""
    if _state["installed"]:
        return
    _state["installed"] = True

    original_options = tk.Misc._options

    def options(self: Any, cnf: Any, kw: Any = None) -> Any:
        if english():
            if isinstance(cnf, dict):
                cnf = _cnf_hook(self, dict(cnf))
            if isinstance(kw, dict):
                kw = _cnf_hook(self, dict(kw))
        return original_options(self, cnf, kw)

    def _cnf_hook(widget: Any, cnf: dict[str, Any]) -> dict[str, Any]:
        if isinstance(widget, ttk.Combobox):
            var = cnf.get("textvariable")
            if isinstance(var, tk.Variable) or "values" in cnf:
                shadow, values = _combo_proxy(
                    widget, var if isinstance(var, tk.Variable) else None, cnf.get("values")
                )
                if shadow is not None:
                    cnf["textvariable"] = shadow
                if "values" in cnf:
                    cnf["values"] = values
            return cnf
        if "text" in cnf and isinstance(cnf["text"], str):
            cnf["text"] = translate(cnf["text"])
        if isinstance(widget, (tk.Label, ttk.Label)) and isinstance(cnf.get("textvariable"), tk.Variable):
            cnf["textvariable"] = _shadow_label_var(widget, cnf["textvariable"])
        return cnf

    tk.Misc._options = options  # type: ignore[method-assign]

    original_format = ttk._format_optdict

    def format_optdict(optdict: Any, script: bool = False, ignore: Any = None) -> Any:
        if english() and isinstance(optdict, dict):
            optdict = _translate_options(optdict)
        return original_format(optdict, script, ignore)

    ttk._format_optdict = format_optdict  # type: ignore[assignment]

    original_title = tk.Wm.wm_title

    def wm_title(self: Any, string: Any = None) -> Any:
        return original_title(self, translate(string) if string is not None else None)

    tk.Wm.wm_title = tk.Wm.title = wm_title  # type: ignore[method-assign]

    def wrap_dialog(module: Any, name: str, text_args: tuple[str, ...]) -> None:
        original: Callable[..., Any] = getattr(module, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if english():
                args = tuple(translate(arg) if index < len(text_args) else arg for index, arg in enumerate(args))
                for key in text_args:
                    if key in kwargs:
                        kwargs[key] = translate(kwargs[key])
            return original(*args, **kwargs)

        setattr(module, name, wrapper)

    for name in ("showinfo", "showwarning", "showerror", "askyesno", "askokcancel", "askyesnocancel", "askquestion", "askretrycancel"):
        wrap_dialog(messagebox, name, ("title", "message"))
    for name in ("askstring", "askinteger", "askfloat"):
        wrap_dialog(simpledialog, name, ("title", "prompt"))
    for name in ("askopenfilename", "askopenfilenames", "asksaveasfilename", "askdirectory"):
        original = getattr(filedialog, name)

        def file_wrapper(*args: Any, _original: Callable[..., Any] = original, **kwargs: Any) -> Any:
            if english() and "title" in kwargs:
                kwargs["title"] = translate(kwargs["title"])
            return _original(*args, **kwargs)

        setattr(filedialog, name, file_wrapper)
