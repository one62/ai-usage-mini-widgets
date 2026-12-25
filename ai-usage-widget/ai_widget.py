"""Combined single-window switching widget for Codex, Gemini, and Claude usage."""

from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import uuid
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tkinter import Label, messagebox

_WIDGET_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _WIDGET_DIR.parent
_CODEX_DIR = _REPO_ROOT / "codex-usage-widget"
_GEMINI_DIR = _REPO_ROOT / "gemini-usage-widget"
_CLAUDE_DIR = _REPO_ROOT / "claude-usage-widget"
for _path in map(str, (_REPO_ROOT, _WIDGET_DIR, _CODEX_DIR, _GEMINI_DIR, _CLAUDE_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import claude_usage
import codex_settings
import codex_usage
import gemini_usage
from ai_details import DetailAction, DetailsWindow, ServiceDetails, UsageLine
from ai_settings import (
    PROVIDER_KEYS,
    ROTATE_INTERVALS,
    load_settings,
    save_settings,
)
from common.widget_base import (
    MUTED,
    TEXT,
    YELLOW,
    BaseUsageWidget,
    PopupMenu,
    recovery_delay,
    reset_short,
    run_single_instance,
)


RUN_VALUE = "AIUsageWidget"
PROVIDER_ORDER = PROVIDER_KEYS
PROVIDER_LABELS = {"codex": "Codex", "gemini": "Gemini", "claude": "Claude"}
PROVIDER_USAGE = {"codex": codex_usage, "gemini": gemini_usage, "claude": claude_usage}
CLAUDE_USAGE_PAGE_URL = "https://claude.ai/settings/usage"


def _resolve_logo_path(filename: str, source_subdir: str) -> Path:
    bundled = Path(__file__).resolve().parent / "assets" / filename
    if bundled.exists():
        return bundled
    return _REPO_ROOT / source_subdir / "assets" / filename


@dataclass
class _ProviderRuntime:
    key: str
    snapshot: object | None = None
    refreshing: bool = False
    fetch_generation: int = 0
    failure_count: int = 0
    connection_failed: bool = False
    last_error: str = ""
    auth_required: bool = False
    scheduled_after_id: str | None = None
    recovery_after_id: str | None = None
    watchdog_after_id: str | None = None


class UsageWidget(BaseUsageWidget):
    APP_TITLE = "AI Usage"
    RUN_VALUE = RUN_VALUE
    _force_claude_query = False

    def __init__(self) -> None:
        self._init_base(script_path=Path(__file__).resolve().with_name("widget.py"))
        self.active_provider: str = self.settings.active_provider
        self.rotate_interval_seconds: int = self.settings.rotate_interval_seconds
        self.rotate_step = tk.IntVar(
            master=self.root,
            value=ROTATE_INTERVALS.index(self.rotate_interval_seconds),
        )
        self.hover_transparency = tk.IntVar(
            master=self.root, value=self.settings.hover_transparency
        )
        self._rotate_after_id: str | None = None
        self.providers: dict[str, _ProviderRuntime] = {
            key: _ProviderRuntime(key=key) for key in PROVIDER_ORDER
        }
        self.provider_results: queue.Queue[tuple[str, int, str, object]] = queue.Queue()
        self.resetting = False
        self.reset_state_unreadable = False
        try:
            self.pending_reset = codex_settings.load_pending_reset()
        except (OSError, ValueError, RecursionError):
            self.pending_reset = None
            self.reset_state_unreadable = True
        self.reset_results: queue.Queue[tuple[str, object]] = queue.Queue()
        self._reset_drain_after_id: str | None = None
        self._build()
        self._finalize_init()

    @staticmethod
    def _settings_tuple(settings) -> tuple:
        return (
            settings.transparency,
            settings.x,
            settings.y,
            settings.movement_locked,
            settings.hover_transparency_enabled,
            settings.active_provider,
            settings.enabled_providers,
            settings.rotate_interval_seconds,
            settings.hover_transparency,
        )

    def _load_widget_settings(self):
        return load_settings()

    def _save_widget_settings(self, settings) -> None:
        save_settings(settings)

    def _save_preferences(self) -> None:
        if getattr(self, "rotate_step", None) is not None:
            step = max(0, min(len(ROTATE_INTERVALS) - 1, self.rotate_step.get()))
            self.rotate_interval_seconds = ROTATE_INTERVALS[step]
        self.settings.active_provider = self.active_provider
        self.settings.rotate_interval_seconds = self.rotate_interval_seconds
        self.settings.hover_transparency = self.hover_transparency.get()
        super()._save_preferences()

    def _sync_active_aliases(self) -> None:
        rt = self.providers[self.active_provider]
        self.snapshot = rt.snapshot
        self.refreshing = rt.refreshing
        self.failure_count = rt.failure_count
        self.connection_failed = rt.connection_failed
        self.last_error = rt.last_error
        self.auth_required = rt.auth_required

    def _build(self) -> None:
        logo_paths = {
            "codex": _resolve_logo_path("codex-logo.png", "codex-usage-widget"),
            "gemini": _resolve_logo_path("gemini-logo.png", "gemini-usage-widget"),
            "claude": _resolve_logo_path("claude-logo.png", "claude-usage-widget"),
        }
        initial_logo = logo_paths[self.active_provider]
        self._build_header_shell(
            logo_path=initial_logo,
            five_fg=TEXT,
            week_fg=TEXT,
        )

        self._logos: dict[str, tk.PhotoImage] = {}
        if getattr(self, "_logo_image", None) is not None:
            self._logos[self.active_provider] = self._logo_image
        for key, path in logo_paths.items():
            if key in self._logos:
                continue
            try:
                self._logos[key] = tk.PhotoImage(master=self.root, file=str(path))
            except tk.TclError:
                pass

        self.reset_status = Label(
            self.header, bg=self.header.cget("bg"), fg=TEXT, font=self.five_title.cget("font")
        )

        self.menu = PopupMenu(self.root, self._menu_closed, reserve_indicator_space=True)
        self.menu.add_command(label="지금 새로고침", command=self._refresh_now)
        self._refresh_index = self.menu.index("end")
        self.menu.add_command(label="세부 설정…", command=self._open_details)
        self.menu.add_separator()
        self.menu.add_scale(
            label="자동 전환",
            variable=self.rotate_step,
            command=self._set_rotate_step,
            from_=0,
            to=len(ROTATE_INTERVALS) - 1,
            resolution=1,
            format_value=self._format_rotate_step,
            max_value_text="30초",
        )
        self.menu.add_separator()
        self._add_common_preference_menu_items(self.menu)
        self.menu.add_separator()
        self.menu.add_command(label="종료", command=self._exit_by_user)

        self.details = DetailsWindow(
            self.root,
            {key: PROVIDER_LABELS[key] for key in PROVIDER_ORDER},
            self._logos,
            get_details=self._service_details,
            on_toggle=self._set_provider_enabled,
            on_status=self._on_provider_status_click,
            hover_enabled=self.hover_transparency_enabled,
            hover_transparency=self.hover_transparency,
            on_hover_toggle=self._toggle_hover_transparency,
            on_hover_transparency=self._set_hover_transparency,
        )

        self._fit_content_width(min_width=0)
        self._render_active_provider()

    def _next_provider(self) -> str:
        """Return the next enabled service, or the current one when it is the only one."""
        start = PROVIDER_ORDER.index(self.active_provider)
        for offset in range(1, len(PROVIDER_ORDER) + 1):
            key = PROVIDER_ORDER[(start + offset) % len(PROVIDER_ORDER)]
            if key in self.settings.enabled_providers:
                return key
        return self.active_provider

    def _hover_transparency_percent(self) -> int:
        return self.hover_transparency.get()

    def _hover_alpha(self, alpha: float) -> float:
        # The user picks this value here, so apply it exactly, even if it is less transparent.
        return 1.0 - self._hover_transparency_percent() / 100

    def _set_hover_transparency(self, _value: int) -> None:
        self._apply_transparency(self.transparency.get())
        self._schedule_settings_save()

    def _open_details(self) -> None:
        self.details.show()

    def _dialog_parent(self) -> tk.Misc:
        return self.details.window if self.details.open else self.root

    def _set_provider_enabled(self, key: str, enabled: bool) -> None:
        current = self.settings.enabled_providers
        if enabled == (key in current):
            return
        if not enabled and not self._can_disable_provider(key):
            self.details.update(key)
            return
        self.settings.enabled_providers = tuple(
            name for name in PROVIDER_ORDER if (enabled if name == key else name in current)
        )
        if enabled:
            self._refresh_provider(key)
        else:
            rt = self.providers[key]
            for timer in ("scheduled_after_id", "recovery_after_id", "watchdog_after_id"):
                self._cancel_provider_timer(rt, timer)
            # The new generation makes a late result from the running worker stale.
            self.providers[key] = _ProviderRuntime(
                key=key, fetch_generation=rt.fetch_generation + 1
            )
            if key == self.active_provider:
                self.active_provider = self._next_provider()
        self._render_active_provider()
        self._update_refresh_menu_state()
        self.details.update_all()
        self._schedule_settings_save()
        self._restart_rotate_timer()

    def _can_disable_provider(self, key: str) -> bool:
        return self.settings.enabled_providers != (key,) and not (key == "codex" and self.resetting)

    def _start_extra_timers(self) -> None:
        self._restart_rotate_timer()

    def _can_start_provider_refresh(self, key: str) -> bool:
        rt = self.providers[key]
        if rt.refreshing:
            return False
        if key == "codex" and self.resetting:
            return False
        return True

    def _query_provider_usage(self, key: str, timeout: float = 18.0):
        if key == "claude":
            force, self._force_claude_query = self._force_claude_query, False
            return claude_usage.query_usage(timeout=timeout, force=force)
        return PROVIDER_USAGE[key].query_usage(timeout=timeout)

    @staticmethod
    def _is_provider_auth_error(key: str, exc: Exception) -> bool:
        return isinstance(exc, PROVIDER_USAGE[key].AuthRequiredError)

    def _on_provider_status_click(self, key: str) -> None:
        rt = self.providers[key]
        if rt.auth_required and key == "codex":
            self._open_chatgpt()
        elif rt.auth_required and key == "gemini":
            self._open_antigravity()
        elif rt.connection_failed or rt.last_error:
            # Only Claude Code can renew the Claude login, so its message explains what to do.
            messagebox.showinfo(
                f"{self.APP_TITLE} - {PROVIDER_LABELS[key]}",
                f"최근 연결 오류:\n\n{rt.last_error or '알 수 없는 연결 오류입니다.'}",
                parent=self._dialog_parent(),
            )
            self._ensure_topmost()

    def _open_claude_usage_page(self) -> None:
        webbrowser.open(CLAUDE_USAGE_PAGE_URL)

    def _open_chatgpt(self) -> None:
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            executables = codex_usage.find_codex_executables()
            if not executables:
                raise OSError("Codex executable not found")
            subprocess.Popen([executables[0], "app"], creationflags=creation_flags)
        except OSError:
            webbrowser.open("https://chatgpt.com/")

    def _open_antigravity(self) -> None:
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            executables = gemini_usage.find_antigravity_executables()
            if not executables:
                raise OSError("Antigravity executable not found")
            subprocess.Popen([executables[0]], creationflags=creation_flags)
        except OSError:
            webbrowser.open("https://gemini.google.com/")

    def refresh(self) -> None:
        for key in self.settings.enabled_providers:
            self._refresh_provider(key)

    def _refresh_now(self) -> None:
        # Claude otherwise answers from its 15-minute cache.
        self._force_claude_query = (
            "claude" in self.settings.enabled_providers and not self.providers["claude"].refreshing
        )
        self.refresh()

    def _cancel_provider_timer(self, rt: _ProviderRuntime, attr_name: str) -> None:
        timer_id = getattr(rt, attr_name, None)
        if timer_id is not None:
            setattr(rt, attr_name, None)
            try:
                self.root.after_cancel(timer_id)
            except tk.TclError:
                pass

    def _refresh_provider(self, key: str) -> None:
        if key not in self.settings.enabled_providers or not self._can_start_provider_refresh(key):
            return
        rt = self.providers[key]
        self._cancel_provider_timer(rt, "scheduled_after_id")
        self._cancel_provider_timer(rt, "recovery_after_id")
        self._cancel_provider_timer(rt, "watchdog_after_id")
        rt.refreshing = True
        rt.fetch_generation += 1
        generation = rt.fetch_generation
        self._provider_changed(key)
        if key == self.active_provider:
            self._sync_active_aliases()
            if rt.snapshot is None:
                self._set_metric_layout(five_hour=False, weekly=False, loading=True)
        threading.Thread(target=self._fetch_provider_worker, args=(key, generation), daemon=True).start()
        rt.watchdog_after_id = self.root.after(
            50_000, lambda k=key, g=generation: self._fetch_provider_watchdog(k, g)
        )
        self._ensure_drain_results()

    def _fetch_provider_worker(self, key: str, generation: int) -> None:
        last_error: Exception | None = None
        for delay in (0.0, 2.0):
            if delay:
                time.sleep(delay)
            try:
                snapshot = self._query_provider_usage(key, timeout=18.0)
                self.provider_results.put((key, generation, "ok", snapshot))
                return
            except Exception as exc:
                if self._is_provider_auth_error(key, exc):
                    self.provider_results.put((key, generation, "error", exc))
                    return
                last_error = exc
        self.provider_results.put(
            (key, generation, "error", last_error or RuntimeError("알 수 없는 오류"))
        )

    def _fetch_provider_watchdog(self, key: str, generation: int) -> None:
        rt = self.providers[key]
        rt.watchdog_after_id = None
        if not rt.refreshing or generation != rt.fetch_generation:
            return
        rt.fetch_generation += 1
        rt.refreshing = False
        self._handle_provider_error(key, "사용량 조회가 50초를 초과했습니다.")

    def _drain_results(self) -> None:
        self._drain_results_after_id = None
        if getattr(self, "_closing", False):
            return
        try:
            while True:
                try:
                    key, generation, kind, payload = self.provider_results.get_nowait()
                except queue.Empty:
                    break
                rt = self.providers.get(key)
                if rt is None or generation != rt.fetch_generation:
                    continue
                self._cancel_provider_timer(rt, "watchdog_after_id")
                rt.refreshing = False
                if kind == "ok" and payload is not None:
                    self._cancel_provider_timer(rt, "recovery_after_id")
                    self._cancel_provider_timer(rt, "scheduled_after_id")
                    rt.connection_failed = False
                    rt.last_error = ""
                    rt.auth_required = False
                    rt.failure_count = 0
                    rt.snapshot = payload
                    self._provider_changed(key)
                    self._render_active_provider()
                    rt.scheduled_after_id = self.root.after(
                        60_000, lambda k=key: self._scheduled_provider_refresh(k)
                    )
                else:
                    auth_required = isinstance(payload, Exception) and self._is_provider_auth_error(
                        key, payload
                    )
                    message = str(payload) if payload else "알 수 없는 오류"
                    self._handle_provider_error(key, message, auth_required=auth_required)
        except Exception as exc:
            for rt in self.providers.values():
                rt.refreshing = False
            self._update_refresh_menu_state()
            self._handle_provider_error(self.active_provider, str(exc) or "렌더링 오류")
        finally:
            if (
                any(rt.refreshing for rt in self.providers.values())
                and not getattr(self, "_closing", False)
            ):
                self._drain_results_after_id = self.root.after(100, self._drain_results)

    def _handle_provider_error(
        self, key: str, message: str = "", *, auth_required: bool = False
    ) -> None:
        rt = self.providers[key]
        rt.connection_failed = True
        rt.last_error = message or "connection failed"
        rt.auth_required = auth_required
        self._cancel_provider_timer(rt, "scheduled_after_id")
        if auth_required:
            self._cancel_provider_timer(rt, "recovery_after_id")
        rt.failure_count += 1
        self._provider_changed(key)
        if key == self.active_provider:
            self._sync_active_aliases()
            if rt.snapshot is None:
                self._set_metric_layout(five_hour=False, weekly=False)
            self._render_provider_connection_issue(key)
        if auth_required:
            rt.scheduled_after_id = self.root.after(
                60_000, lambda k=key: self._scheduled_provider_refresh(k)
            )
        elif rt.recovery_after_id is None:
            delay = recovery_delay(rt.failure_count)
            rt.recovery_after_id = self.root.after(
                delay * 1000, lambda k=key: self._recovery_provider_refresh(k)
            )

    def _scheduled_provider_refresh(self, key: str) -> None:
        rt = self.providers[key]
        rt.scheduled_after_id = None
        if getattr(self, "_closing", False):
            return
        if not self._can_start_provider_refresh(key):
            rt.scheduled_after_id = self.root.after(
                60_000, lambda k=key: self._scheduled_provider_refresh(k)
            )
            return
        self._refresh_provider(key)

    def _recovery_provider_refresh(self, key: str) -> None:
        rt = self.providers[key]
        rt.recovery_after_id = None
        if getattr(self, "_closing", False):
            return
        if not self._can_start_provider_refresh(key):
            rt.recovery_after_id = self.root.after(
                1_000, lambda k=key: self._recovery_provider_refresh(k)
            )
            return
        self._refresh_provider(key)

    def _provider_changed(self, key: str) -> None:
        """Reflect one service's new state everywhere except the main metrics."""
        self._update_refresh_menu_state()
        self.details.update(key)

    def _update_refresh_menu_state(self) -> None:
        can_refresh = any(
            self._can_start_provider_refresh(key) for key in self.settings.enabled_providers
        )
        self.menu.entryconfigure(self._refresh_index, state="normal" if can_refresh else "disabled")

    def _update_connection_status(self) -> None:
        # The base class calls this for its menu row; here the details window shows it.
        self.details.update(self.active_provider)

    def _provider_status(self, key: str) -> tuple[str, str]:
        """Return the status text and its kind, which decides the color and the error link."""
        rt = self.providers[key]
        if key not in self.settings.enabled_providers:
            return "꺼짐", "idle"
        if rt.refreshing:
            return "조회 중", "busy"
        if rt.auth_required:
            return "로그인 필요", "error"
        if rt.connection_failed or rt.last_error:
            return "재연결 중", "error"
        return ("정상", "ok") if rt.snapshot is not None else ("확인 전", "idle")

    def _render_connection_issue(self) -> None:
        self._render_provider_connection_issue(self.active_provider)

    def _render_provider_connection_issue(self, key: str) -> None:
        if key != self.active_provider:
            return
        rt = self.providers[key]
        if not rt.connection_failed and not rt.last_error:
            return
        label = self._connection_issue_label()
        if rt.snapshot is not None and rt.failure_count < 3 and not rt.auth_required:
            label.configure(text="retry", fg=YELLOW)
        else:
            label.configure(text="offline", fg=MUTED)

    def _render_active_provider(self) -> None:
        key = self.active_provider
        self._sync_active_aliases()
        logo_label = getattr(self, "logo_label", None)
        if logo_label is not None and key in getattr(self, "_logos", {}):
            logo_label.configure(image=self._logos[key])

        rt = self.providers[key]
        if key == "codex":
            if self.resetting and hasattr(self, "reset_status"):
                self.reset_status.place(x=0, y=0, relwidth=1, relheight=1)
                self.reset_status.lift()
        else:
            if hasattr(self, "reset_status"):
                self.reset_status.place_forget()

        self._render_provider_metrics()

        if rt.connection_failed or rt.last_error:
            self._render_provider_connection_issue(key)

    def _provider_windows(self, key: str) -> tuple:
        """Return the service's five-hour and weekly windows."""
        snapshot = self.providers[key].snapshot
        if snapshot is None:
            return None, None
        if key == "codex":
            return snapshot.metric_windows
        return snapshot.five_hour, snapshot.seven_day

    def _shows_five_hour(self, key: str) -> bool:
        five, week = self._provider_windows(key)
        if key == "codex":
            has_usage = five is not None or week is not None
            return has_usage and self.providers[key].snapshot.has_five_hour_limit is not False
        return five is not None

    def _render_provider_metrics(self) -> None:
        five, week = self._provider_windows(self.active_provider)
        show_five = self._shows_five_hour(self.active_provider)
        other_shows_five = any(
            self._shows_five_hour(key)
            for key in self.settings.enabled_providers
            if key != self.active_provider
        )

        self._set_metric_layout(
            five_hour=show_five,
            weekly=five is not None or week is not None,
            reserve_five_hour=week is not None and not show_five and other_shows_five,
            loading=self.snapshot is None and self.refreshing,
        )
        self._render_metric_window(
            title_label=self.five_title,
            value_label=self.five_label,
            reset_label=self.reset_compact,
            meter=self.five_meter,
            used_percent=five.used_percent if five else None,
            resets_at=five.resets_at if five else None,
        )
        self._render_metric_window(
            title_label=self.week_title,
            value_label=self.week_label,
            reset_label=self.week_reset,
            meter=self.week_meter,
            used_percent=week.used_percent if week else None,
            resets_at=week.resets_at if week else None,
            weekly=True,
        )

    def _service_details(self, key: str) -> ServiceDetails:
        status, status_kind = self._provider_status(key)
        enabled = key in self.settings.enabled_providers
        info, extra_usage, actions = {
            "codex": self._codex_details,
            "gemini": self._gemini_details,
            "claude": self._claude_details,
        }[key]()
        five, week = self._provider_windows(key)
        return ServiceDetails(
            enabled=enabled,
            can_toggle=not enabled or self._can_disable_provider(key),
            status=status,
            status_kind=status_kind,
            info=info,
            usage=(
                self._usage_line("5시간", five),
                self._usage_line("주간", week, weekly=True),
                *extra_usage,
            ),
            actions=actions,
        )

    @staticmethod
    def _usage_line(label: str, window, *, weekly: bool = False) -> UsageLine:
        if window is None:
            return UsageLine(label, None)
        reset = reset_short(window.resets_at, weekly=weekly) if window.resets_at is not None else ""
        return UsageLine(label, window.used_percent, reset)

    def _codex_details(self) -> tuple[tuple, tuple, tuple]:
        snapshot = self.providers["codex"].snapshot
        account = plan = credit = "—"
        reset_credit = "조회 불가"
        if snapshot is not None:
            account = snapshot.account or "—"
            if snapshot.plan.lower() != "unknown":
                plan = snapshot.plan[:1].upper() + snapshot.plan[1:]
            credit = self._codex_credit_text(snapshot)
            count = snapshot.reset_credit_count
            if count is not None:
                reset_credit = f"{count}개"
                if count:
                    reset_credit += f" · {self._reset_expiry_label(snapshot)}"
        info = (
            ("계정", account),
            ("요금제", plan),
            ("크레딧", credit),
            ("초기화권", reset_credit),
        )
        actions = (self._reset_action(), DetailAction("ChatGPT 열기", self._open_chatgpt))
        return info, (), actions

    @staticmethod
    def _codex_credit_text(snapshot) -> str:
        if snapshot.unlimited_credits:
            return "무제한"
        if snapshot.credit_balance is None or not snapshot.credit_balance.is_finite():
            return "—"
        try:
            return f"{snapshot.credit_balance.quantize(Decimal('0.01'))}"
        except InvalidOperation:
            return str(snapshot.credit_balance)

    def _gemini_details(self) -> tuple[tuple, tuple, tuple]:
        snapshot = self.providers["gemini"].snapshot
        account = plan = credit = "—"
        shared_five = shared_week = None
        if snapshot is not None:
            account, plan = snapshot.account_email or "—", snapshot.plan
            if snapshot.credit_balance is not None:
                credit = f"{snapshot.credit_balance}"
            shared_five = snapshot.claude_gpt_five_hour
            shared_week = snapshot.claude_gpt_seven_day
        info = (("계정", account), ("요금제", plan), ("크레딧", credit))
        shared_usage = (
            self._usage_line("Claude·GPT 5시간", shared_five),
            self._usage_line("Claude·GPT 주간", shared_week, weekly=True),
        )
        return info, shared_usage, (DetailAction("Antigravity 열기", self._open_antigravity),)

    def _claude_details(self) -> tuple[tuple, tuple, tuple]:
        snapshot = self.providers["claude"].snapshot
        plan = fetched = "—"
        if snapshot is not None:
            plan = snapshot.plan
            fetched = f"{datetime.fromtimestamp(snapshot.fetched_at):%H:%M}"
        info = (("요금제", plan), ("마지막 조회", fetched))
        return info, (), (DetailAction("사용량 페이지 열기", self._open_claude_usage_page),)

    def _update_time_labels(self) -> None:
        if self.providers[self.active_provider].snapshot is not None:
            five, week = self._provider_windows(self.active_provider)
            self.reset_compact.configure(
                text=reset_short(five.resets_at if five else None), fg=MUTED
            )
            self.week_reset.configure(
                text=reset_short(week.resets_at if week else None, weekly=True), fg=MUTED
            )
        self.details.update_all()

    def _update_clock(self) -> None:
        if getattr(self, "_closing", False):
            return
        self._ensure_topmost()
        self._update_time_labels()
        self._render_provider_connection_issue(self.active_provider)
        self.root.after(60_000, self._update_clock)

    def _on_menu_opening(self) -> None:
        self.menu.entryconfigure(
            self._hover_menu_index,
            label=f"마우스를 올리면 투명도 {self._hover_transparency_percent()}%",
        )

    def _show_menu(self, x: int, y: int) -> None:
        self._cancel_timer("_rotate_after_id")
        super()._show_menu(x, y)

    def _menu_closed(self) -> None:
        super()._menu_closed()
        self._restart_rotate_timer()

    def _needs_hover_polling(self) -> bool:
        return True

    def _can_hover_leave_switch(self) -> bool:
        return (
            not getattr(self, "_closing", False)
            and not getattr(self, "_menu_open", False)
            and not getattr(self, "resetting", False)
            and not getattr(self, "_right_captured", False)
            and getattr(self, "drag_origin", None) is None
        )

    def _on_hover_changed(self, hovered: bool) -> None:
        if hovered:
            self._cancel_timer("_rotate_after_id")
            return
        if self._can_hover_leave_switch():
            self.switch_provider()
        self._restart_rotate_timer()

    def switch_provider(self) -> None:
        self._show_provider(self._next_provider())

    def _show_provider(self, key: str) -> None:
        if key != self.active_provider:
            self.active_provider = key
            self._render_active_provider()

    def _can_auto_rotate(self) -> bool:
        return (
            not getattr(self, "_closing", False)
            and self.rotate_interval_seconds > 0
            and len(self.settings.enabled_providers) > 1
            and not getattr(self, "_menu_open", False)
            and not getattr(self, "resetting", False)
            and not getattr(self, "_hovered", False)
        )

    def _restart_rotate_timer(self) -> None:
        self._cancel_timer("_rotate_after_id")
        if self._can_auto_rotate():
            self._rotate_after_id = self.root.after(
                self.rotate_interval_seconds * 1000,
                self._auto_rotate_tick,
            )

    def _auto_rotate_tick(self) -> None:
        self._rotate_after_id = None
        if self._sync_hover_state() or self._rotate_after_id is not None:
            return
        if not self._can_auto_rotate():
            return
        self.switch_provider()
        self._restart_rotate_timer()

    @staticmethod
    def _format_rotate_step(step: int) -> str:
        clamped = max(0, min(len(ROTATE_INTERVALS) - 1, step))
        seconds = ROTATE_INTERVALS[clamped]
        return "끄기" if seconds == 0 else f"{seconds}초"

    def _set_rotate_step(self, step: int) -> None:
        clamped = max(0, min(len(ROTATE_INTERVALS) - 1, step))
        self.rotate_interval_seconds = ROTATE_INTERVALS[clamped]
        self._restart_rotate_timer()
        self._schedule_settings_save()

    # Codex reset-credit management
    def _reset_action(self) -> DetailAction:
        rt = self.providers["codex"]
        snapshot = rt.snapshot
        retry = self.pending_reset is not None
        can_start = (
            not rt.connection_failed
            and snapshot is not None
            and snapshot.reset_credit_id is not None
            and snapshot.executable is not None
        )
        enabled = (
            "codex" in self.settings.enabled_providers
            and not self.resetting
            and not rt.refreshing
            and not self.reset_state_unreadable
            and (retry or can_start)
        )
        label = "사용 결과 확인" if retry else "초기화권 사용"
        if self.resetting:
            label = self.reset_status.cget("text")
        elif self.reset_state_unreadable:
            label = "초기화권 사용 불가 (요청 기록 확인 필요)"
        elif (
            snapshot is not None
            and snapshot.reset_credit_count
            and not retry
            and not can_start
            and not rt.connection_failed
        ):
            label = "초기화권 사용 불가 (대상 확인 필요)"
        return DetailAction(label, self._use_reset_credit, enabled)

    @staticmethod
    def _reset_expiry_label(snapshot) -> str:
        expires_at = snapshot.reset_credit_expires_at
        if expires_at is None and snapshot.reset_credit_id is not None:
            return "만료일 없음"
        if expires_at is not None:
            try:
                return f"{datetime.fromtimestamp(expires_at):%Y.%m.%d.} 만료"
            except (OverflowError, OSError, ValueError):
                pass
        return "만료일 조회 불가"

    def _use_reset_credit(self) -> None:
        rt = self.providers["codex"]
        if self.resetting or rt.refreshing or self.reset_state_unreadable:
            return
        request = self.pending_reset
        snapshot = rt.snapshot
        retry = request is not None
        if retry:
            prompt = "이전 요청에서 초기화권이 사용됐는지 확인할까요?\n초기화권을 추가로 사용하지 않습니다."
        else:
            if (
                rt.connection_failed
                or snapshot is None
                or not snapshot.reset_credit_id
                or not snapshot.executable
            ):
                return
            request = codex_settings.PendingReset(
                str(uuid.uuid4()), snapshot.executable, snapshot.reset_credit_id, snapshot.account_id
            )
            expiry = self._reset_expiry_label(snapshot)
            prompt = (
                "초기화권 1개를 사용해 Codex 사용량을 초기화할까요?\n"
                "이 초기화권이 적용되는 사용 한도만 초기화됩니다.\n\n"
                f"사용할 초기화권 · {expiry}"
            )
            if snapshot.reset_credit_details_limited:
                prompt += "\n확인할 수 있는 초기화권 중에서 선택했습니다."
        title = "사용 결과 확인" if retry else "사용량 초기화"
        if not messagebox.askyesno(title, prompt, parent=self._dialog_parent()):
            self._ensure_topmost()
            return
        self._ensure_topmost()
        if self._closing or "codex" not in self.settings.enabled_providers:
            return
        rt = self.providers["codex"]  # Turning Codex off and on replaces it.
        if self.resetting or rt.refreshing:
            messagebox.showinfo("사용량 초기화", "조회가 끝난 뒤 다시 선택해 주세요.", parent=self._dialog_parent())
            self._ensure_topmost()
            return
        if not retry and (
            rt.connection_failed or rt.snapshot is not snapshot or self.pending_reset is not None
        ):
            return
        if not retry:
            try:
                codex_settings.save_pending_reset(request)
            except OSError:
                messagebox.showwarning(
                    "사용량 초기화",
                    "요청을 저장하지 못해 초기화를 시작할 수 없습니다. 잠시 후 다시 시도하세요.",
                    parent=self._dialog_parent(),
                )
                self._ensure_topmost()
                return
            self.pending_reset = request
        elif self.pending_reset != request:
            return
        self.resetting = True
        self._cancel_timer("_rotate_after_id")
        self.reset_status.configure(text="사용 결과 확인 중…" if retry else "사용량 초기화 중…")
        if self.active_provider == "codex":
            self.reset_status.place(x=0, y=0, relwidth=1, relheight=1)
            self.reset_status.lift()
        self._provider_changed("codex")
        threading.Thread(target=self._reset_worker, args=(request,), daemon=True).start()
        self._ensure_drain_reset_results()

    def _ensure_drain_reset_results(self) -> None:
        if getattr(self, "_reset_drain_after_id", None) is None and not getattr(self, "_closing", False):
            self._reset_drain_after_id = self.root.after(100, self._drain_reset_results)

    def _reset_worker(self, request: codex_settings.PendingReset) -> None:
        try:
            outcome = codex_usage.consume_reset_credit(
                request.key, request.executable, request.credit_id, account_id=request.account_id
            )
            self.reset_results.put(("ok", outcome))
        except codex_usage.UsageError as exc:
            self.reset_results.put(("error", exc))
        except Exception:
            self.reset_results.put(("error", ""))

    def _drain_reset_results(self) -> None:
        self._reset_drain_after_id = None
        if getattr(self, "_closing", False):
            return
        try:
            kind, payload = self.reset_results.get_nowait()
        except queue.Empty:
            if self.resetting:
                self._reset_drain_after_id = self.root.after(100, self._drain_reset_results)
            return
        self._sync_hover_state()
        self.resetting = False
        self.reset_status.place_forget()
        self._update_refresh_menu_state()
        self._restart_rotate_timer()
        if kind == "ok":
            try:
                codex_settings.save_pending_reset(None)
            except OSError:
                pass
            else:
                self.pending_reset = None
            messages = {
                "reset": "초기화권 1개를 사용했습니다. 사용량에 반영되기까지 잠시 걸릴 수 있습니다.",
                "alreadyRedeemed": "앞선 요청에서 이미 초기화권을 사용했습니다.",
                "nothingToReset": "지금은 사용량을 초기화할 필요가 없습니다. 초기화권은 다음에 사용할 수 있습니다.",
                "noCredit": "사용할 수 있는 초기화권이 없습니다.",
            }
            self._refresh_provider("codex")
            messagebox.showinfo(
                "사용량 초기화",
                messages.get(str(payload), "초기화권 사용 요청을 처리했습니다."),
                parent=self._dialog_parent(),
            )
            self._ensure_topmost()
        else:
            self._provider_changed("codex")
            if isinstance(payload, codex_usage.ResetAccountUnverifiedError):
                self._offer_archive_pending_reset(str(payload))
            else:
                reason = "초기화권 사용 여부를 확인하지 못했습니다."
                if isinstance(payload, codex_usage.UsageTimeoutError):
                    reason = "응답이 늦어 초기화권 사용 여부를 확인하지 못했습니다."
                elif isinstance(payload, codex_usage.UsageError):
                    reason = str(payload) or reason
                messagebox.showwarning(
                    "사용 결과 확인",
                    f"{reason}\n\n‘세부 설정’에서 ‘사용 결과 확인’을 선택하세요.",
                    parent=self._dialog_parent(),
                )
            self._ensure_topmost()

    def _offer_archive_pending_reset(self, detail: str) -> None:
        request = self.pending_reset
        if request is None or not messagebox.askyesno(
            "초기화권 요청 기록 보관",
            f"{detail}\n\n원래 Codex 계정에서 처리 결과를 직접 확인한 경우, "
            "이전 기록을 보관하고 새 요청을 허용하시겠습니까?",
            parent=self._dialog_parent(),
        ):
            return
        if self._closing or self.resetting or self.pending_reset != request:
            return
        try:
            codex_settings.archive_pending_reset(request)
        except (OSError, ValueError, RecursionError):
            messagebox.showwarning("사용량 초기화", "요청 기록을 보관하지 못했습니다.", parent=self._dialog_parent())
        else:
            self.pending_reset = None
            self._provider_changed("codex")
            self._refresh_provider("codex")

    def _close(self) -> None:
        self._cancel_timer("_rotate_after_id")
        self._cancel_timer("_reset_drain_after_id")
        for rt in getattr(self, "providers", {}).values():
            self._cancel_provider_timer(rt, "scheduled_after_id")
            self._cancel_provider_timer(rt, "recovery_after_id")
            self._cancel_provider_timer(rt, "watchdog_after_id")
        super()._close()


def main() -> None:
    run_single_instance(
        r"Local\AIUsageMiniWidget",
        "AI 사용량 위젯",
        lambda: UsageWidget().run(),
    )


if __name__ == "__main__":
    main()
