"""Detailed settings window: one card per service plus a card for display settings."""

from __future__ import annotations

import ctypes
import math
import tkinter as tk
from ctypes import wintypes
from dataclasses import dataclass
from tkinter import font as tkfont
from typing import Callable

from ai_settings import MAX_ROTATE_INTERVAL
from common.widget_base import (
    BOLD_FONT_FAMILY,
    FONT_FAMILY,
    MUTED,
    TEXT,
    YELLOW,
    clamp_position,
    monitor_work_area,
    usage_color,
)


WINDOW_TITLE = "세부 설정"
_BACKGROUND = "#1C1B20"
_CARD = "#29282F"
_CARD_BORDER = "#3A3942"
_TRACK = "#424149"
_BUTTON = "#3A3942"
_BUTTON_HOVER = "#4B4A55"
_LABEL = "#9F9CA9"
_DISABLED = "#77747F"
_ACCENT = "#A5E9C1"
_BUSY = "#A3E1F7"
_ROTATE_SLIDER_MAX = 60  # Longer intervals are typed in, so one second stays easy to pick.

STATUS_COLORS = {"ok": _ACCENT, "busy": _BUSY, "error": YELLOW, "idle": _DISABLED}


@dataclass(frozen=True)
class UsageLine:
    label: str
    used_percent: int | None
    reset: str = ""


@dataclass(frozen=True)
class DetailAction:
    label: str
    command: Callable[[], None]
    enabled: bool = True


@dataclass(frozen=True)
class ServiceDetails:
    """Everything one card displays; the window itself holds no usage state."""

    enabled: bool
    can_toggle: bool
    status: str
    status_kind: str
    info: tuple[tuple[str, str], ...]
    usage: tuple[UsageLine, ...]
    actions: tuple[DetailAction, ...]


def _blend(front: str, back: str, amount: float) -> str:
    pairs = ((int(front[i : i + 2], 16), int(back[i : i + 2], 16)) for i in (1, 3, 5))
    return "#" + "".join(f"{round(b + (f - b) * amount):02X}" for f, b in pairs)


def _colorref(color: str) -> int:
    """Convert #RRGGBB to the reversed byte order Windows uses."""
    return int(color[5:7] + color[3:5] + color[1:3], 16)


def _pill_image(
    master: tk.Misc, width: int, height: int, color: str, knob: tuple[float, str] | None = None
) -> tk.PhotoImage:
    """Draw a smooth pill, which Tk's canvas cannot do, with an optional round knob."""
    radius = height / 2

    def coverage(x: float, y: float, left: float, right: float, size: float) -> float:
        nearest = min(max(x, left), right)
        return max(0.0, min(1.0, size - math.hypot(x - nearest, y - radius) + 0.5))

    rows = []
    for row in range(height):
        pixels = []
        for column in range(width):
            x, y = column + 0.5, row + 0.5
            pixel = _blend(color, _CARD, coverage(x, y, radius, width - radius, radius))
            if knob is not None:
                pixel = _blend(knob[1], pixel, coverage(x, y, knob[0], knob[0], radius - 3))
            pixels.append(pixel)
        rows.append("{" + " ".join(pixels) + "}")
    image = tk.PhotoImage(master=master, width=width, height=height)
    image.put(" ".join(rows))
    return image


class _Theme:
    """Fonts and images shared by the cards, sized from the DPI-aware font."""

    def __init__(self, root: tk.Tk) -> None:
        self.font = tkfont.nametofont("TkMenuFont", root=root).copy()
        self.font.configure(family=FONT_FAMILY)
        self.title_font = self.font.copy()
        self.title_font.configure(family=BOLD_FONT_FAMILY, size=self.font.actual("size") + 2)
        self.bold_font = self.font.copy()
        self.bold_font.configure(family=BOLD_FONT_FAMILY)

        height = max(16, self.font.metrics("linespace") + 2)
        width, radius = round(height * 1.8), height / 2
        off, on = (radius, width - radius)
        self.switch_images = {
            (False, True): _pill_image(root, width, height, _TRACK, (off, MUTED)),
            (True, True): _pill_image(root, width, height, _ACCENT, (on, _BACKGROUND)),
            (False, False): _pill_image(root, width, height, _TRACK, (off, _DISABLED)),
            (True, False): _pill_image(
                root, width, height, _blend(_ACCENT, _CARD, 0.4), (on, _CARD)
            ),
        }
        dot = max(8, round(height * 0.45))
        self.dots = {
            kind: _pill_image(root, dot, dot, color) for kind, color in STATUS_COLORS.items()
        }
        self.bar_height = max(5, round(height * 0.3))
        self.knob = _pill_image(root, height - 4, height - 4, TEXT)


class _Switch(tk.Label):
    """On/off switch that follows its variable, wherever the value is changed."""

    def __init__(
        self, parent: tk.Misc, theme: _Theme, variable: tk.BooleanVar, command: Callable[[], None]
    ) -> None:
        super().__init__(
            parent,
            bg=_CARD,
            bd=0,
            takefocus=True,
            highlightthickness=1,
            highlightbackground=_CARD,
            highlightcolor=MUTED,
        )
        self._theme, self._variable, self._command = theme, variable, command
        self.enabled = True
        self.bind("<Button-1>", self.toggle)
        self.bind("<space>", self.toggle)
        self.bind("<Return>", self.toggle)
        trace = variable.trace_add("write", lambda *_args: self._draw())
        self.bind("<Destroy>", lambda _event: variable.trace_remove("write", trace))
        self._draw()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        self._draw()

    def toggle(self, _event: tk.Event | None = None) -> str:
        if self.enabled:
            self._variable.set(not self._variable.get())
            self._command()
        return "break"

    def _draw(self) -> None:
        self.configure(
            image=self._theme.switch_images[bool(self._variable.get()), self.enabled],
            cursor="hand2" if self.enabled else "arrow",
        )


class _Slider(tk.Canvas):
    """Slider from zero that matches the switches and usage bars."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: _Theme,
        variable: tk.IntVar,
        command: Callable[[int], None],
        *,
        maximum: int,
        step: int,
    ) -> None:
        super().__init__(
            parent,
            width=1,  # The card stretches it to its own width.
            height=theme.knob.height(),
            bg=_CARD,
            bd=0,
            cursor="hand2",
            takefocus=True,
            highlightthickness=1,
            highlightbackground=_CARD,
            highlightcolor=MUTED,
        )
        self._theme, self._variable, self._command = theme, variable, command
        self._maximum, self._step = maximum, step
        self.bind("<Button-1>", self._point)
        self.bind("<B1-Motion>", self._point)
        self.bind("<Left>", lambda _event: self.set_value(variable.get() - step))
        self.bind("<Right>", self._increase)
        self.bind("<Configure>", lambda _event: self._draw())
        trace = variable.trace_add("write", lambda *_args: self._draw())
        self.bind("<Destroy>", lambda _event: variable.trace_remove("write", trace))

    def set_value(self, value: float) -> None:
        number = max(0, min(self._maximum, round(value / self._step) * self._step))
        if number != self._variable.get():
            self._variable.set(number)
            self._command(number)

    def _increase(self, _event: tk.Event) -> None:
        # A typed value may be past the slider's end; do not pull it back.
        if self._variable.get() < self._maximum:
            self.set_value(self._variable.get() + self._step)

    def _track(self) -> tuple[float, float]:
        """Return where the knob's center is at zero and at the maximum."""
        margin = self._theme.knob.width() / 2 + 1
        return margin, max(margin + 1, self.winfo_width() - margin)

    def _point(self, event: tk.Event) -> None:
        self.focus_set()
        left, right = self._track()
        self.set_value((event.x - left) / (right - left) * self._maximum)

    def _draw(self) -> None:
        self.delete("all")
        left, right = self._track()
        x = left + (right - left) * min(1, self._variable.get() / self._maximum)
        middle = self.winfo_height() / 2
        top = round(middle - self._theme.bar_height / 2)
        bottom = top + self._theme.bar_height
        self.create_rectangle(left, top, right, bottom, fill=_TRACK, outline="")
        self.create_rectangle(left, top, x, bottom, fill=_ACCENT, outline="")
        # Whole pixels, because Tk's rounding would otherwise cut off the knob's last row.
        size = self._theme.knob.height()
        self.create_image(
            round(x - size / 2), round(middle - size / 2), image=self._theme.knob, anchor="nw"
        )


class _NumberEntry(tk.Entry):
    """Digits-only field that applies its number on Enter or when it loses focus."""

    def __init__(
        self,
        parent: tk.Misc,
        theme: _Theme,
        variable: tk.IntVar,
        command: Callable[[int], None],
        *,
        maximum: int,
    ) -> None:
        super().__init__(
            parent,
            width=len(str(maximum)) + 1,
            justify="right",
            bg=_BUTTON,
            fg=TEXT,
            insertbackground=TEXT,
            selectbackground=_ACCENT,
            selectforeground=_BACKGROUND,
            relief="flat",
            bd=2,
            highlightthickness=1,
            highlightbackground=_BUTTON,
            highlightcolor=_ACCENT,
            font=theme.bold_font,
        )
        self._variable, self._command, self._maximum = variable, command, maximum
        self._show()
        allowed = self.register(
            lambda text: not text
            or (text.isascii() and text.isdigit() and len(text) <= len(str(maximum)))
        )
        self.configure(validate="key", validatecommand=(allowed, "%P"))
        self.bind("<FocusIn>", lambda _event: self.selection_range(0, "end"))
        self.bind("<FocusOut>", lambda _event: self.commit())
        self.bind("<Return>", lambda _event: self.commit())
        trace = variable.trace_add("write", lambda *_args: self._show())
        self.bind("<Destroy>", lambda _event: variable.trace_remove("write", trace))

    def commit(self) -> None:
        """Apply the typed number; an empty field goes back to the current one."""
        text = self.get()
        number = min(self._maximum, int(text)) if text else self._variable.get()
        changed = number != self._variable.get()
        self._variable.set(number)  # Also rewrites the text, such as 007 or 9999.
        if changed:
            self._command(number)

    def _show(self) -> None:
        self.delete(0, "end")
        self.insert(0, str(self._variable.get()))


def _card(parent: tk.Misc) -> tk.Frame:
    """Return the padded inside of a bordered card; the caller places its parent."""
    card = tk.Frame(
        parent,
        bg=_CARD,
        highlightthickness=1,
        highlightbackground=_CARD_BORDER,
        highlightcolor=_CARD_BORDER,  # Otherwise it lights up while a control inside has focus.
    )
    inner = tk.Frame(card, bg=_CARD)
    inner.pack(fill="both", expand=True, padx=14, pady=12)
    return inner


class DetailsWindow:
    def __init__(
        self,
        root: tk.Tk,
        services: dict[str, str],
        logos: dict[str, tk.PhotoImage],
        *,
        get_details: Callable[[str], ServiceDetails],
        on_toggle: Callable[[str, bool], None],
        on_status: Callable[[str], None],
        rotate_interval: int,
        on_rotate_interval: Callable[[int], None],
        hover_enabled: tk.BooleanVar,
        hover_transparency: tk.IntVar,
        on_hover_toggle: Callable[[], None],
        on_hover_transparency: Callable[[int], None],
    ) -> None:
        self.root = root
        self._get_details = get_details
        self.open = False
        self.theme = _Theme(root)

        self.window = tk.Toplevel(root, bg=_BACKGROUND)
        self.window.withdraw()
        self.window.title(WINDOW_TITLE)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        self._set_icon()
        self._use_dark_title_bar()

        grid = tk.Frame(self.window, bg=_BACKGROUND)
        grid.pack(padx=7, pady=7)
        card_width = self.theme.font.measure("0") * 44
        for column in range(2):
            grid.columnconfigure(column, minsize=card_width, uniform="cards")

        # Two columns keep the window short enough for scaled laptop screens.
        self.cards: dict[str, _ServiceCard] = {}
        for index, (key, name) in enumerate(services.items()):
            inner = _card(grid)
            inner.master.grid(row=index // 2, column=index % 2, sticky="nsew", padx=5, pady=5)
            self.cards[key] = _ServiceCard(
                inner,
                self.theme,
                name,
                logos.get(key),
                on_toggle=lambda enabled, k=key: on_toggle(k, enabled),
                on_status=lambda k=key: on_status(k),
            )
        inner = _card(grid)
        index = len(self.cards)
        inner.master.grid(row=index // 2, column=index % 2, sticky="nsew", padx=5, pady=5)
        self.display = _DisplayCard(
            inner,
            self.theme,
            rotate_interval,
            on_rotate_interval,
            hover_enabled,
            hover_transparency,
            on_hover_toggle,
            on_hover_transparency,
        )
        self.window.bind("<Button-1>", self._leave_entry)

    def update(self, key: str) -> None:
        if self.open:
            self.cards[key].render(self._get_details(key))

    def update_all(self) -> None:
        for key in self.cards:
            self.update(key)

    def show(self) -> None:
        if not self.open:
            self.open = True
            self.update_all()
            self._place_near_widget()
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    def close(self) -> None:
        self.display.interval.commit()
        self.open = False
        self.window.withdraw()

    def _leave_entry(self, event: tk.Event) -> None:
        """Let a click anywhere else finish typing, as other Windows apps do."""
        entry = self.display.interval
        if event.widget is not entry and self.window.focus_get() is entry:
            self.window.focus_set()

    def _place_near_widget(self) -> None:
        self.window.update_idletasks()
        frame_width, frame_height = self._frame_size()
        width = self.window.winfo_reqwidth() + frame_width
        height = self.window.winfo_reqheight() + frame_height
        x = self.root.winfo_x()
        y = self.root.winfo_y() + self.root.winfo_height() + 8
        area = monitor_work_area(self.root.winfo_x(), self.root.winfo_y(), width, height)
        x, y = clamp_position(x, y, width, height, area)
        # Only the position is set, so the window still grows with its content.
        self.window.geometry(f"+{x}+{y}")

    def _frame_size(self) -> tuple[int, int]:
        """Return what the title bar and borders add, which Tk's sizes leave out."""
        user32 = ctypes.WinDLL("user32")
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        for function in (user32.GetWindowRect, user32.GetClientRect):
            function.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        handle = user32.GetAncestor(self.window.winfo_id(), 2)  # GA_ROOT
        outer, client = wintypes.RECT(), wintypes.RECT()
        user32.GetWindowRect(handle, ctypes.byref(outer))
        user32.GetClientRect(handle, ctypes.byref(client))
        return (
            outer.right - outer.left - client.right,
            outer.bottom - outer.top - client.bottom,
        )

    def _set_icon(self) -> None:
        self._icon = tk.PhotoImage(master=self.root, width=32, height=32)
        for left, top, color in ((4, 16, _ACCENT), (13, 9, _BUSY), (22, 3, YELLOW)):
            self._icon.put(color, to=(left, top, left + 7, 29))
        self.window.iconphoto(False, self._icon)

    def _use_dark_title_bar(self) -> None:
        """Match the dark cards; Windows ignores the parts its version does not support."""
        try:
            self.window.update_idletasks()
            user32, dwmapi = ctypes.WinDLL("user32"), ctypes.WinDLL("dwmapi")
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            dwmapi.DwmSetWindowAttribute.argtypes = [
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            handle = user32.GetAncestor(self.window.winfo_id(), 2)  # GA_ROOT
            for attribute, number in (
                (20, 1),  # DWMWA_USE_IMMERSIVE_DARK_MODE
                (35, _colorref(_BACKGROUND)),  # DWMWA_CAPTION_COLOR, instead of the accent color
                (36, _colorref(TEXT)),  # DWMWA_TEXT_COLOR
            ):
                value = ctypes.c_int(number)
                dwmapi.DwmSetWindowAttribute(
                    handle, attribute, ctypes.byref(value), ctypes.sizeof(value)
                )
        except (AttributeError, OSError):
            pass


class _ServiceCard:
    def __init__(
        self,
        inner: tk.Frame,
        theme: _Theme,
        name: str,
        logo: tk.PhotoImage | None,
        *,
        on_toggle: Callable[[bool], None],
        on_status: Callable[[], None],
    ) -> None:
        self._theme = theme
        self.enabled = tk.BooleanVar(master=inner, value=True)

        header = tk.Frame(inner, bg=_CARD)
        header.pack(fill="x")
        if logo is not None:
            tk.Label(header, image=logo, bg=_CARD, bd=0).pack(side="left", padx=(0, 8))
        tk.Label(header, text=name, bg=_CARD, fg=TEXT, bd=0, font=theme.title_font).pack(side="left")
        self.switch = _Switch(
            header, theme, self.enabled, lambda: on_toggle(self.enabled.get())
        )
        self.switch.pack(side="right")
        self.status = tk.Button(
            header,
            command=on_status,
            bg=_CARD,
            activebackground=_CARD,
            fg=YELLOW,
            activeforeground=YELLOW,
            disabledforeground=MUTED,
            relief="flat",
            bd=0,
            padx=0,
            font=theme.font,
        )
        self.status.pack(side="right", padx=(0, 12))
        self.dot = tk.Label(header, bg=_CARD, bd=0)
        self.dot.pack(side="right", padx=(0, 6))

        self.hint = tk.Label(
            inner,
            text="켜면 위젯에 표시하고 사용량을 조회해요.",
            anchor="w",
            bd=0,
            bg=_CARD,
            fg=_LABEL,
            font=theme.font,
        )
        self.body = tk.Frame(inner, bg=_CARD)
        self._usage_frame = tk.Frame(self.body, bg=_CARD)
        self._usage_frame.pack(fill="x", pady=(10, 0))
        self._usage_frame.columnconfigure(1, weight=1)
        tk.Frame(self.body, bg=_CARD_BORDER, height=1).pack(fill="x", pady=8)
        self._info_frame = tk.Frame(self.body, bg=_CARD)
        self._info_frame.pack(fill="x")
        self._info_frame.columnconfigure(1, weight=1)
        self._actions_frame = tk.Frame(self.body, bg=_CARD)
        # At the bottom, so the buttons of neighboring cards line up.
        self._actions_frame.pack(side="bottom", fill="x", pady=(10, 0))
        self.usage: list[_UsageRow] = []
        self.info: list[tuple[tk.Label, tk.Label]] = []
        self.buttons: list[tk.Button] = []

    def render(self, details: ServiceDetails) -> None:
        self.enabled.set(details.enabled)
        self.switch.set_enabled(details.can_toggle)
        has_error = details.status_kind == "error"
        self.dot.configure(image=self._theme.dots[details.status_kind])
        self.status.configure(
            text=f"{details.status} · 자세히" if has_error else details.status,
            state="normal" if has_error else "disabled",
            cursor="hand2" if has_error else "arrow",
        )
        if not details.enabled:
            self.body.pack_forget()
            self.hint.pack(fill="x", pady=(10, 0))
            return
        self.hint.pack_forget()
        self.body.pack(fill="both", expand=True)

        while len(self.usage) < len(details.usage):
            self.usage.append(_UsageRow(self._usage_frame, self._theme, len(self.usage)))
        for row, line in zip(self.usage, details.usage):
            row.render(line)
        while len(self.info) < len(details.info):
            self._add_info_row()
        for (label, value), (label_text, value_text) in zip(self.info, details.info):
            label.configure(text=label_text)
            value.configure(text=value_text)
        while len(self.buttons) < len(details.actions):
            self._add_button()
        for button, action in zip(self.buttons, details.actions):
            button.configure(
                text=action.label,
                command=action.command,
                state="normal" if action.enabled else "disabled",
                cursor="hand2" if action.enabled else "arrow",
                bg=_BUTTON,
            )

    def _add_info_row(self) -> None:
        index = len(self.info)
        label = tk.Label(self._info_frame, bg=_CARD, fg=_LABEL, bd=0, font=self._theme.font)
        label.grid(row=index, column=0, sticky="w", pady=2)
        value = tk.Label(self._info_frame, bg=_CARD, fg=TEXT, bd=0, font=self._theme.font)
        value.grid(row=index, column=1, sticky="e", padx=(12, 0), pady=2)
        self.info.append((label, value))

    def _add_button(self) -> None:
        button = tk.Button(
            self._actions_frame,
            fg=TEXT,
            activebackground=_BUTTON_HOVER,
            activeforeground=TEXT,
            disabledforeground=_DISABLED,
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=self._theme.font,
        )

        def hover(color: str) -> None:
            if str(button.cget("state")) != "disabled":
                button.configure(bg=color)

        button.bind("<Enter>", lambda _event: hover(_BUTTON_HOVER), add="+")
        button.bind("<Leave>", lambda _event: hover(_BUTTON), add="+")
        button.pack(side="left", padx=(0, 6))
        self.buttons.append(button)


class _UsageRow:
    def __init__(self, parent: tk.Frame, theme: _Theme, index: int) -> None:
        self._percent: int | None = None
        self.label = tk.Label(parent, bg=_CARD, fg=MUTED, bd=0, font=theme.font)
        self.label.grid(row=index, column=0, sticky="w", pady=2)
        self.bar = tk.Canvas(
            parent, width=60, height=theme.bar_height, bg=_TRACK, bd=0, highlightthickness=0
        )
        self.bar.grid(row=index, column=1, sticky="ew", padx=10)
        self.bar.bind("<Configure>", lambda _event: self._draw())
        self.percent = tk.Label(
            parent, bg=_CARD, bd=0, width=5, anchor="e", font=theme.bold_font
        )
        self.percent.grid(row=index, column=2, sticky="e")
        self.reset = tk.Label(
            parent, bg=_CARD, fg=_LABEL, bd=0, width=8, anchor="e", font=theme.font
        )
        self.reset.grid(row=index, column=3, sticky="e")

    def render(self, line: UsageLine) -> None:
        self._percent = line.used_percent
        known = line.used_percent is not None
        self.label.configure(text=line.label)
        self.percent.configure(
            text=f"{line.used_percent}%" if known else "—",
            fg=usage_color(line.used_percent) if known else _LABEL,
        )
        self.reset.configure(text=line.reset)
        self._draw()

    def _draw(self) -> None:
        self.bar.delete("all")
        if self._percent:
            width = max(2, round(self.bar.winfo_width() * min(100, self._percent) / 100))
            self.bar.create_rectangle(
                0, 0, width, self.bar.winfo_height(), fill=usage_color(self._percent), outline=""
            )


class _DisplayCard:
    def __init__(
        self,
        inner: tk.Frame,
        theme: _Theme,
        rotate_interval: int,
        on_rotate_interval: Callable[[int], None],
        hover_enabled: tk.BooleanVar,
        hover_transparency: tk.IntVar,
        on_hover_toggle: Callable[[], None],
        on_hover_transparency: Callable[[int], None],
    ) -> None:
        header = tk.Frame(inner, bg=_CARD)
        header.pack(fill="x", pady=(0, 6))
        tk.Label(header, text="자동 전환", bg=_CARD, fg=TEXT, bd=0, font=theme.title_font).pack(
            side="left"
        )
        tk.Label(header, text="초", bg=_CARD, fg=MUTED, bd=0, font=theme.font).pack(side="right")
        seconds = tk.IntVar(master=inner, value=rotate_interval)
        self.interval = _NumberEntry(
            header, theme, seconds, on_rotate_interval, maximum=MAX_ROTATE_INTERVAL
        )
        self.interval.pack(side="right", padx=(0, 6))
        self.interval_slider = _Slider(
            inner, theme, seconds, on_rotate_interval, maximum=_ROTATE_SLIDER_MAX, step=1
        )
        self.interval_slider.pack(fill="x")
        self._hint(
            inner, theme, f"0초면 꺼져요. 숫자로는 {MAX_ROTATE_INTERVAL}초까지 넣을 수 있어요."
        )
        tk.Frame(inner, bg=_CARD_BORDER, height=1).pack(fill="x", pady=10)

        header = tk.Frame(inner, bg=_CARD)
        header.pack(fill="x")
        tk.Label(
            header, text="마우스를 올렸을 때", bg=_CARD, fg=TEXT, bd=0, font=theme.title_font
        ).pack(side="left")
        self.switch = _Switch(header, theme, hover_enabled, on_hover_toggle)
        self.switch.pack(side="right")

        caption = tk.Frame(inner, bg=_CARD)
        caption.pack(fill="x", pady=(10, 4))
        tk.Label(caption, text="투명도", bg=_CARD, fg=MUTED, bd=0, font=theme.font).pack(side="left")
        self.value = tk.Label(caption, bg=_CARD, fg=TEXT, bd=0, font=theme.bold_font)
        self.value.pack(side="right")

        def changed(number: int) -> None:
            self.value.configure(text=f"{number}%")
            on_hover_transparency(number)

        self.value.configure(text=f"{hover_transparency.get()}%")
        self.slider = _Slider(
            inner, theme, hover_transparency, changed, maximum=100, step=10
        )
        self.slider.pack(fill="x")
        self._hint(inner, theme, "평소 투명도는 우클릭 메뉴에서 바꿀 수 있어요.")

    @staticmethod
    def _hint(parent: tk.Frame, theme: _Theme, text: str) -> None:
        tk.Label(
            parent, text=text, anchor="w", bg=_CARD, fg=_LABEL, bd=0, font=theme.font
        ).pack(fill="x", pady=(6, 0))
