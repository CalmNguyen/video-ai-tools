"""Keep every tool usable on small screens (laptops, 125-150% Windows scaling).

1. install(): window sizes asked by the tools are clamped to the screen; a window that
   would not fit opens maximized, and minsize never exceeds the screen.
2. scroll_body(window): a frame to build the window in. On a big screen it simply fills
   the window (same look as before); when the content needs more room than the window
   has, scrollbars appear and the mouse wheel scrolls, so no button is ever cut off.
"""

from __future__ import annotations

import re
from typing import Any

import tkinter as tk
from tkinter import ttk


# Room left for the taskbar and the window title bar.
SCREEN_MARGIN_W = 16
SCREEN_MARGIN_H = 72
# Text boxes and lists may shrink to this height before the whole window scrolls.
MIN_SCROLLER = 90
# Widgets that scroll with the wheel on their own.
_SELF_SCROLLING = (tk.Text, tk.Listbox, ttk.Treeview, ttk.Combobox, tk.Canvas)
_bodies: list["ScrollBody"] = []
_installed = {"done": False}


def usable_size(widget: tk.Misc) -> tuple[int, int]:
    return (
        max(400, widget.winfo_screenwidth() - SCREEN_MARGIN_W),
        max(300, widget.winfo_screenheight() - SCREEN_MARGIN_H),
    )


def install() -> None:
    if _installed["done"]:
        return
    _installed["done"] = True
    original_geometry = tk.Wm.wm_geometry
    original_minsize = tk.Wm.wm_minsize

    def wm_geometry(self: Any, newGeometry: Any = None) -> Any:
        if isinstance(newGeometry, str):
            match = re.fullmatch(r"(\d+)x(\d+)(.*)", newGeometry.strip())
            if match:
                width, height, rest = int(match.group(1)), int(match.group(2)), match.group(3)
                max_w, max_h = usable_size(self)
                if width > max_w or height > max_h:
                    newGeometry = f"{min(width, max_w)}x{min(height, max_h)}{rest if rest else '+0+0'}"
                    try:
                        # Bigger than the screen: open maximized instead (Windows / Tk "zoomed").
                        self.after_idle(lambda: _maximize(self))
                    except tk.TclError:
                        pass
        return original_geometry(self, newGeometry)

    def wm_minsize(self: Any, width: Any = None, height: Any = None) -> Any:
        if isinstance(width, int) and isinstance(height, int):
            max_w, max_h = usable_size(self)
            # Content scrolls, so a smaller minimum is always safe.
            width, height = min(width, max_w - 40), min(height, max_h - 40)
        return original_minsize(self, width, height)

    tk.Wm.wm_geometry = tk.Wm.geometry = wm_geometry  # type: ignore[method-assign]
    tk.Wm.wm_minsize = tk.Wm.minsize = wm_minsize  # type: ignore[method-assign]


def _maximize(window: Any) -> None:
    try:
        window.state("zoomed")
    except tk.TclError:
        try:
            window.attributes("-zoomed", True)  # Linux
        except tk.TclError:
            pass


class ScrollBody:
    def __init__(self, window: tk.Misc):
        self.window = window
        self.outer = ttk.Frame(window)
        self.outer.pack(fill="both", expand=True)
        self.outer.rowconfigure(0, weight=1)
        self.outer.columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(self.outer, highlightthickness=0, borderwidth=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vbar = ttk.Scrollbar(self.outer, orient="vertical", command=self.canvas.yview)
        self.hbar = ttk.Scrollbar(self.outer, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=self.vbar.set, xscrollcommand=self.hbar.set)
        self.inner = ttk.Frame(self.canvas)
        self.item = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self._last: tuple[int, ...] = ()
        self._busy = False
        self._apply_background()
        self.canvas.bind("<Configure>", lambda _e: self.sync())
        self.canvas.bind("<Map>", lambda _e: self.canvas.after(50, self.sync))
        self.inner.bind("<Configure>", lambda _e: self.sync())
        _bodies.append(self)
        if len(_bodies) == 1:
            window.bind_all("<MouseWheel>", _on_wheel, add="+")
            window.bind_all("<Shift-MouseWheel>", _on_shift_wheel, add="+")
        # Content can grow later (rows added, text shown): check now and then.
        self._poll()

    def _apply_background(self) -> None:
        try:
            color = ttk.Style(self.window).lookup("TFrame", "background") or self.window.cget("background")
            self.canvas.configure(background=color)
        except tk.TclError:
            pass

    def _poll(self) -> None:
        try:
            if not self.canvas.winfo_exists():
                _bodies.remove(self)
                return
        except (tk.TclError, ValueError):
            return
        self.sync()
        self.canvas.after(400, self._poll)

    def sync(self) -> None:
        try:
            cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
            rw, rh = self.inner.winfo_reqwidth(), self.inner.winfo_reqheight()
        except tk.TclError:
            return
        # Ask for the content's natural size (capped to the screen), so windows that set no
        # geometry of their own, like the launcher, still open at the right size.
        max_w, max_h = usable_size(self.window)
        want = (min(rw, max_w), min(rh, max_h))
        if want != getattr(self, "_want", None):
            self._want = want
            self.canvas.configure(width=want[0], height=want[1])
        if cw <= 1 or ch <= 1:
            return
        if not self.canvas.winfo_viewable():
            # Positions are only real once the window is on screen; fit again then.
            self._last = ()
            self.canvas.itemconfigure(self.item, width=max(cw, rw), height=max(ch, rh))
            return
        state = (cw, ch, rw, rh)
        if state == self._last or self._busy:
            return
        self._last = state
        self._busy = True
        try:
            width, height = self._fit(cw, ch, rw, rh)
        finally:
            self._busy = False
        self.canvas.configure(scrollregion=(0, 0, width, height))
        self._show(self.vbar, height > ch, row=0, column=1, sticky="ns")
        self._show(self.hbar, width > cw, row=1, column=0, sticky="ew")

    def _fit(self, cw: int, ch: int, rw: int, rh: int) -> tuple[int, int]:
        """Smallest size >= the window at which nothing is cut off: text boxes and lists
        shrink first (down to MIN_SCROLLER px), only then the window scrolls."""
        width, height = cw, ch
        if rw <= cw and rh <= ch:
            self.canvas.itemconfigure(self.item, width=cw, height=ch)
            return cw, ch
        for _ in range(8):
            self.canvas.itemconfigure(self.item, width=width, height=height)
            self.inner.update_idletasks()
            need_w, need_h = self._shortfall(width, height)
            if need_w <= 0 and need_h <= 0:
                break
            width = min(max(width, rw), width + max(0, need_w)) if need_w > 0 else width
            height = min(max(height, rh), height + max(0, need_h)) if need_h > 0 else height
        self.canvas.itemconfigure(self.item, width=width, height=height)
        return width, height

    def _shortfall(self, width: int, height: int) -> tuple[int, int]:
        """How much is cut off at the right/bottom, or missing for a too-small text box."""
        base_x, base_y = self.inner.winfo_rootx(), self.inner.winfo_rooty()
        need_w = need_h = 0
        stack = list(self.inner.winfo_children())
        while stack:
            widget = stack.pop()
            try:
                if not widget.winfo_ismapped():
                    continue
                right = widget.winfo_rootx() - base_x + widget.winfo_width()
                bottom = widget.winfo_rooty() - base_y + widget.winfo_height()
                need_w = max(need_w, right - width)
                need_h = max(need_h, bottom - height)
                if isinstance(widget, (tk.Text, tk.Listbox, ttk.Treeview)):
                    # Small boxes (a 3-line prompt) only need their own height.
                    floor = min(MIN_SCROLLER, widget.winfo_reqheight())
                    need_h = max(need_h, floor - widget.winfo_height())
                    continue
                stack.extend(widget.winfo_children())
            except tk.TclError:
                continue
        return need_w, need_h

    @staticmethod
    def _show(bar: ttk.Scrollbar, visible: bool, **grid: Any) -> None:
        if visible and not bar.winfo_ismapped():
            bar.grid(**grid)
        elif not visible and bar.winfo_ismapped():
            bar.grid_remove()

    def scrollable(self) -> bool:
        return self.vbar.winfo_ismapped() or self.hbar.winfo_ismapped()


def scroll_body(window: tk.Misc) -> ttk.Frame:
    """Build the window's content in the returned frame instead of the window itself."""
    install()
    return ScrollBody(window).inner


def _body_for(widget: Any) -> ScrollBody | None:
    if widget is None:
        return None
    name = str(widget)
    # Innermost body first (a dialog inside a tool window has its own).
    for body in sorted(_bodies, key=lambda b: -len(str(b.canvas))):
        try:
            if name.startswith(str(body.canvas)) and body.scrollable():
                return body
        except tk.TclError:
            continue
    return None


def _scrolls_itself(widget: Any, body: ScrollBody) -> bool:
    current = widget
    while current is not None and current is not body.canvas:
        if isinstance(current, _SELF_SCROLLING):
            return True
        current = getattr(current, "master", None)
    return False


def _wheel(event: Any, horizontal: bool) -> None:
    try:
        widget = event.widget.winfo_containing(event.x_root, event.y_root)
    except (tk.TclError, AttributeError, KeyError):
        widget = getattr(event, "widget", None)
    body = _body_for(widget)
    if body is None or _scrolls_itself(widget, body):
        return
    steps = -1 if event.delta > 0 else 1
    if horizontal:
        body.canvas.xview_scroll(steps * 3, "units")
    else:
        body.canvas.yview_scroll(steps * 3, "units")


def _on_wheel(event: Any) -> None:
    _wheel(event, horizontal=False)


def _on_shift_wheel(event: Any) -> None:
    _wheel(event, horizontal=True)
