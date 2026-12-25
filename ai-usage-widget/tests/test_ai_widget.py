import os
import queue
import sys
import tempfile
import tkinter as tk
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock


_WIDGET_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = _WIDGET_DIR.parent
_CODEX_DIR = _REPO_ROOT / "codex-usage-widget"
_GEMINI_DIR = _REPO_ROOT / "gemini-usage-widget"
_CLAUDE_DIR = _REPO_ROOT / "claude-usage-widget"
for _path in map(str, (_REPO_ROOT, _WIDGET_DIR, _CODEX_DIR, _GEMINI_DIR, _CLAUDE_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ai_settings
import ai_widget
import claude_usage
import codex_settings
import codex_usage
import gemini_usage
from ai_settings import (
    DEFAULT_PROVIDER,
    DEFAULT_ROTATE_INTERVAL,
    CombinedWidgetSettings,
    load_settings_from_path,
    save_settings_to_path,
    validate_settings,
)
from ai_widget import UsageWidget, _ProviderRuntime
from common.widget_base import (
    MUTED,
    TEXT,
    TRACK,
    WINDOW_WIDTH,
    YELLOW,
    enable_dpi_awareness,
    load_bundled_fonts,
    usage_color,
)


def _make_codex_snapshot(*, five_pct=25, week_pct=60, weekly_only=False):
    primary = (
        codex_usage.UsageWindow(five_pct, 300, 1_700_000_000)
        if not weekly_only
        else None
    )
    secondary = codex_usage.UsageWindow(week_pct, 10080, 1_700_500_000)
    return codex_usage.UsageSnapshot(
        plan="plus",
        primary=primary,
        secondary=secondary,
        credit_balance=Decimal("42.5"),
        unlimited_credits=False,
        account="codex@example.com",
        executable=r"C:\codex.exe",
        account_id="acc-1",
    )


def _make_gemini_snapshot(*, five_pct=40, week_pct=80):
    return gemini_usage.UsageSnapshot(
        plan="Google AI Pro",
        account_email="gemini@example.com",
        five_hour=gemini_usage.LimitWindow(five_pct, 1_700_001_000) if five_pct is not None else None,
        seven_day=gemini_usage.LimitWindow(week_pct, 1_700_600_000),
        claude_gpt_five_hour=gemini_usage.LimitWindow(15, 1_700_001_000),
        claude_gpt_seven_day=gemini_usage.LimitWindow(50, 1_700_600_000),
        credit_balance=250,
        fetched_at=1_000_000.0,
    )


def _make_claude_snapshot(*, five_pct=7, week_pct=2):
    return claude_usage.UsageSnapshot(
        plan="Pro",
        five_hour=claude_usage.LimitWindow(five_pct, 1_700_001_000),
        seven_day=claude_usage.LimitWindow(week_pct, 1_700_600_000),
        fetched_at=1_700_000_000,
    )


def _build_headless_widget(active_provider="codex") -> UsageWidget:
    widget = UsageWidget.__new__(UsageWidget)
    widget.root = tk.Tk()
    widget.root.withdraw()
    widget.settings = CombinedWidgetSettings(active_provider=active_provider)
    widget._last_saved_state = widget._settings_tuple(widget.settings)
    widget._settings_after_id = None
    widget._settings_ready = True
    widget._closing = False
    widget._hovered = False
    widget._menu_open = False
    widget._input_api = None
    widget._input_hwnd = None
    widget.transparency = tk.IntVar(master=widget.root, value=30)
    widget.movement_locked = tk.BooleanVar(master=widget.root, value=False)
    widget.hover_transparency = tk.IntVar(master=widget.root, value=80)
    widget.hover_transparency_enabled = tk.BooleanVar(master=widget.root, value=True)
    widget.always_on_top = tk.BooleanVar(master=widget.root, value=True)
    widget.autostart = tk.BooleanVar(master=widget.root, value=False)
    widget.active_provider = active_provider
    widget.rotate_interval_seconds = 10
    widget._rotate_after_id = None
    widget.providers = {key: _ProviderRuntime(key=key) for key in ai_settings.PROVIDER_KEYS}
    widget.provider_results = queue.Queue()
    widget.resetting = False
    widget.reset_state_unreadable = False
    widget.pending_reset = None
    widget.reset_results = queue.Queue()
    widget._reset_drain_after_id = None
    widget._drain_results_after_id = None
    widget._build()
    return widget


class CombinedSettingsTests(unittest.TestCase):
    def test_validate_settings_defaults_and_rejects_invalid_values(self):
        defaults = validate_settings("not-a-dict")
        self.assertEqual(defaults.active_provider, DEFAULT_PROVIDER)
        self.assertTrue(defaults.auto_rotate)
        self.assertEqual(defaults.rotate_interval_seconds, DEFAULT_ROTATE_INTERVAL)

        validated = validate_settings(
            {
                "transparency": 45,
                "active_provider": "invalid",
                "rotate_interval_seconds": True,
            }
        )
        self.assertEqual(validated.transparency, 45)
        self.assertEqual(validated.active_provider, DEFAULT_PROVIDER)
        self.assertEqual(validated.rotate_interval_seconds, DEFAULT_ROTATE_INTERVAL)

        for value, expected in ((0, 0), (100, 100), (101, 80), (True, 80), ("50", 80)):
            with self.subTest(hover_transparency=value):
                self.assertEqual(
                    validate_settings({"hover_transparency": value}).hover_transparency, expected
                )

        for value, expected in (
            (0, 0),
            (12, 12),
            (3600, 3600),
            (3601, DEFAULT_ROTATE_INTERVAL),
            (-1, DEFAULT_ROTATE_INTERVAL),
            (2.5, DEFAULT_ROTATE_INTERVAL),
        ):
            with self.subTest(rotate_interval_seconds=value):
                self.assertEqual(
                    validate_settings({"rotate_interval_seconds": value}).rotate_interval_seconds,
                    expected,
                )

        legacy_off = validate_settings({"auto_rotate": False, "rotate_interval_seconds": 10})
        self.assertEqual(legacy_off.rotate_interval_seconds, 0)
        self.assertFalse(legacy_off.auto_rotate)

    def test_atomic_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            self.assertEqual(load_settings_from_path(path), CombinedWidgetSettings())
            expected = CombinedWidgetSettings(
                transparency=60,
                x=200,
                y=50,
                movement_locked=True,
                hover_transparency_enabled=False,
                active_provider="gemini",
                enabled_providers=("gemini", "claude"),
                rotate_interval_seconds=3,
                hover_transparency=40,
            )
            save_settings_to_path(expected, path)
            self.assertEqual(load_settings_from_path(path), expected)

    def test_enabled_providers_are_validated_and_keep_the_active_one_enabled(self):
        self.assertEqual(validate_settings({}).enabled_providers, ai_settings.PROVIDER_KEYS)
        for empty in ([], ["unknown"], "gemini", None):
            with self.subTest(empty=empty):
                self.assertEqual(
                    validate_settings({"enabled_providers": empty}).enabled_providers,
                    ai_settings.PROVIDER_KEYS,
                )
        settings = validate_settings(
            {"enabled_providers": ["claude", "gemini", 1], "active_provider": "codex"}
        )
        self.assertEqual(settings.enabled_providers, ("gemini", "claude"))
        self.assertEqual(settings.active_provider, "gemini")


class ProviderIsolationAndRotationTests(unittest.TestCase):
    def _make_mock_widget(self, active="codex"):
        widget = UsageWidget.__new__(UsageWidget)
        widget.root = mock.Mock()
        widget.root.after.return_value = "timer-1"
        widget.root.winfo_x.return_value = 100
        widget.root.winfo_y.return_value = 100
        widget.root.winfo_rootx.return_value = 100
        widget.root.winfo_rooty.return_value = 100
        widget.root.winfo_width.return_value = 278
        widget.root.winfo_height.return_value = 38
        widget.root.winfo_pointerxy.return_value = (500, 500)
        widget.settings = CombinedWidgetSettings(active_provider=active)
        widget._last_saved_state = widget._settings_tuple(widget.settings)
        widget._settings_after_id = None
        widget._settings_ready = True
        widget._closing = False
        widget._hovered = False
        widget._menu_open = False
        widget._menu_hwnd = None
        widget.drag_origin = None
        widget._drag_threshold = (4, 4)
        widget._mouse_events = queue.SimpleQueue()
        widget.resetting = False
        widget.reset_state_unreadable = False
        widget.pending_reset = None
        widget.reset_results = queue.Queue()
        widget._reset_drain_after_id = None
        widget.transparency = mock.Mock()
        widget.transparency.get.return_value = 30
        widget.movement_locked = mock.Mock()
        widget.movement_locked.get.return_value = False
        widget.hover_transparency_enabled = mock.Mock()
        widget.hover_transparency_enabled.get.return_value = True
        widget.always_on_top = mock.Mock()
        widget.always_on_top.get.return_value = True
        widget._apply_transparency = mock.Mock()
        widget.active_provider = active
        widget.rotate_interval_seconds = 10
        widget._rotate_after_id = None
        widget._drain_results_after_id = None
        widget.providers = {key: _ProviderRuntime(key=key) for key in ai_settings.PROVIDER_KEYS}
        widget.provider_results = queue.Queue()
        widget.menu = mock.Mock(open=False)
        widget._refresh_index = 4
        widget._hover_menu_index = 5
        widget.hover_transparency = mock.Mock()
        widget.hover_transparency.get.return_value = 80
        widget.details = mock.Mock(open=False)
        widget.five_section = mock.Mock()
        widget.five_section.winfo_manager.return_value = "pack"
        widget.five_title = mock.Mock()
        widget.five_label = mock.Mock()
        widget.reset_compact = mock.Mock()
        widget.five_meter = mock.Mock()
        widget.week_title = mock.Mock()
        widget.week_label = mock.Mock()
        widget.week_reset = mock.Mock()
        widget.week_meter = mock.Mock()
        widget.logo_label = mock.Mock()
        widget._logos = {"codex": "codex-img", "gemini": "gemini-img", "claude": "claude-img"}
        widget.reset_status = mock.Mock()
        widget._set_metric_layout = mock.Mock()
        widget._ensure_topmost = mock.Mock()
        return widget

    def test_provider_errors_are_isolated_and_stale_generations_ignored(self):
        widget = self._make_mock_widget("codex")
        codex_snap = _make_codex_snapshot(five_pct=25, week_pct=60)
        widget.providers["codex"].refreshing = True
        widget.providers["codex"].fetch_generation = 2
        widget.providers["gemini"].refreshing = True
        widget.providers["gemini"].fetch_generation = 1

        # Stale Codex generation 1 must be ignored; Gemini auth error only affects Gemini.
        widget.provider_results.put(("codex", 1, "ok", _make_codex_snapshot(five_pct=99)))
        widget.provider_results.put(("gemini", 1, "error", gemini_usage.AuthRequiredError("login")))
        widget.provider_results.put(("codex", 2, "ok", codex_snap))
        widget._drain_results()

        self.assertIs(widget.providers["codex"].snapshot, codex_snap)
        self.assertFalse(widget.providers["codex"].connection_failed)
        self.assertTrue(widget.providers["gemini"].connection_failed)
        self.assertTrue(widget.providers["gemini"].auth_required)
        self.assertIsNone(widget.providers["gemini"].snapshot)
        # Codex UI stayed normal because Codex is active and succeeded.
        widget.five_label.configure.assert_called_with(text="25%", fg=usage_color(25))

        # Switching to Gemini shows offline without losing Codex snapshot.
        widget._show_provider("gemini")
        widget.reset_compact.configure.assert_called_with(text="offline", fg=MUTED)
        self.assertIs(widget.providers["codex"].snapshot, codex_snap)

    def test_watchdog_marks_only_timed_out_provider_failed(self):
        widget = self._make_mock_widget("codex")
        widget.providers["gemini"].refreshing = True
        widget.providers["gemini"].fetch_generation = 3
        widget.providers["codex"].refreshing = True
        widget.providers["codex"].fetch_generation = 1

        widget._fetch_provider_watchdog("gemini", 3)

        self.assertFalse(widget.providers["gemini"].refreshing)
        self.assertTrue(widget.providers["gemini"].connection_failed)
        self.assertEqual(widget.providers["gemini"].fetch_generation, 4)
        self.assertTrue(widget.providers["codex"].refreshing)
        self.assertFalse(widget.providers["codex"].connection_failed)

    def test_auto_rotate_pause_resume_and_interval_cycle(self):
        widget = self._make_mock_widget("codex")
        widget.root.after.return_value = "rot-1"

        widget._start_extra_timers()
        widget.root.after.assert_called_with(10_000, widget._auto_rotate_tick)

        # Auto-rotate switches to Gemini and schedules next tick.
        widget._auto_rotate_tick()
        self.assertEqual(widget.active_provider, "gemini")

        # While menu is open or resetting, auto-rotate pauses.
        widget._menu_open = True
        self.assertFalse(widget._can_auto_rotate())
        widget._menu_open = False
        widget.resetting = True
        self.assertFalse(widget._can_auto_rotate())
        widget.resetting = False

        # Services rotate in order and wrap around.
        widget._auto_rotate_tick()
        self.assertEqual(widget.active_provider, "claude")
        widget._auto_rotate_tick()
        self.assertEqual(widget.active_provider, "codex")

        # Any whole number of seconds works, and 0 turns rotation off.
        for seconds in (0, 1, 7, 45, 3600):
            widget._set_rotate_interval(seconds)
            self.assertEqual(widget.rotate_interval_seconds, seconds)
            if seconds == 0:
                self.assertFalse(widget._can_auto_rotate())
            else:
                self.assertTrue(widget._can_auto_rotate())
                widget.root.after.assert_any_call(seconds * 1000, widget._auto_rotate_tick)

    def test_disabled_provider_is_skipped_and_its_work_is_dropped(self):
        widget = self._make_mock_widget("gemini")
        gemini = widget.providers["gemini"]
        gemini.refreshing, gemini.fetch_generation = True, 3
        gemini.scheduled_after_id = "gemini-timer"

        widget._set_provider_enabled("gemini", False)

        self.assertEqual(widget.settings.enabled_providers, ("codex", "claude"))
        self.assertEqual(widget.active_provider, "claude")
        widget.root.after_cancel.assert_any_call("gemini-timer")
        self.assertIsNotNone(widget._settings_after_id)
        widget.provider_results.put(("gemini", 3, "ok", _make_gemini_snapshot()))
        widget._drain_results()
        self.assertIsNone(widget.providers["gemini"].snapshot)

        widget.switch_provider()
        self.assertEqual(widget.active_provider, "codex")
        widget.switch_provider()
        self.assertEqual(widget.active_provider, "claude")
        with mock.patch.object(ai_widget.threading, "Thread") as thread:
            widget.refresh()
            self.assertEqual(
                [call.kwargs["args"][0] for call in thread.call_args_list], ["codex", "claude"]
            )
            thread.reset_mock()
            widget._set_provider_enabled("gemini", True)
            self.assertEqual(thread.call_args.kwargs["args"][0], "gemini")
        self.assertEqual(widget.settings.enabled_providers, ai_settings.PROVIDER_KEYS)

    def test_last_provider_and_codex_during_reset_cannot_be_disabled(self):
        widget = self._make_mock_widget("codex")
        widget.resetting = True
        widget._set_provider_enabled("codex", False)
        self.assertIn("codex", widget.settings.enabled_providers)

        widget.resetting = False
        widget._set_provider_enabled("gemini", False)
        widget._set_provider_enabled("claude", False)
        widget._set_provider_enabled("codex", False)
        self.assertEqual(widget.settings.enabled_providers, ("codex",))
        self.assertFalse(widget._can_auto_rotate())
        self.assertFalse(widget._service_details("codex").can_toggle)
        self.assertTrue(widget._service_details("claude").can_toggle)

    def test_only_manual_refresh_bypasses_the_claude_cache(self):
        widget = self._make_mock_widget("codex")
        with (
            mock.patch.object(ai_widget.threading, "Thread"),
            mock.patch.object(claude_usage, "query_usage") as query,
        ):
            widget._refresh_now()
            widget._query_provider_usage("claude")
            widget._query_provider_usage("claude")
        self.assertEqual([call.kwargs["force"] for call in query.call_args_list], [True, False])

    def test_claude_login_error_shows_guidance_without_opening_an_app(self):
        widget = self._make_mock_widget("codex")
        widget.providers["claude"].refreshing = True
        widget.provider_results.put(("claude", 0, "error", claude_usage.AuthRequiredError("만료")))
        widget._drain_results()
        self.assertEqual(widget._provider_status("claude"), ("로그인 필요", "error"))
        self.assertFalse(widget.providers["codex"].connection_failed)
        with mock.patch.object(ai_widget.messagebox, "showinfo") as showinfo:
            widget._on_provider_status_click("claude")
        self.assertIn("만료", showinfo.call_args.args[1])

    def test_hover_pauses_auto_rotate_and_leave_immediately_switches(self):
        widget = self._make_mock_widget("codex")
        widget.root.after.return_value = "rot-1"
        self.assertTrue(widget._needs_hover_polling())

        widget._start_extra_timers()
        self.assertEqual(widget._rotate_after_id, "rot-1")

        # Hovering pauses auto-rotate and cancels active timer.
        widget._hovered = True
        widget._on_hover_changed(True)
        widget.root.after_cancel.assert_called_with("rot-1")
        self.assertIsNone(widget._rotate_after_id)
        self.assertFalse(widget._can_auto_rotate())

        # Leaving switches immediately and restarts auto-rotate timer.
        widget.root.after.reset_mock()
        widget.root.after.return_value = "rot-2"
        widget._hovered = False
        widget._on_hover_changed(False)
        self.assertEqual(widget.active_provider, "gemini")
        widget.root.after.assert_called_with(10_000, widget._auto_rotate_tick)

        # Leaving also switches immediately when auto-rotate is off (0s), without starting a timer.
        widget.rotate_interval_seconds = 0
        widget._rotate_after_id = None
        widget.root.after.reset_mock()
        widget._hovered = True
        widget._on_hover_changed(True)
        widget._hovered = False
        widget._on_hover_changed(False)
        self.assertEqual(widget.active_provider, "claude")
        widget.root.after.assert_not_called()

    def test_hover_leave_does_not_switch_on_exempt_states(self):
        # Menu open
        widget = self._make_mock_widget("codex")
        widget._hovered = True
        widget._on_hover_changed(True)
        widget._menu_open = True
        widget._hovered = False
        widget._on_hover_changed(False)
        self.assertEqual(widget.active_provider, "codex")

        # Dragging
        widget = self._make_mock_widget("codex")
        widget.drag_origin = (10, 10)
        widget._hovered = False
        widget._on_hover_changed(False)
        self.assertEqual(widget.active_provider, "codex")

        # Resetting
        widget = self._make_mock_widget("codex")
        widget.resetting = True
        widget._hovered = False
        widget._on_hover_changed(False)
        self.assertEqual(widget.active_provider, "codex")

    def test_hover_sync_prevents_stale_poll_race_conditions(self):
        # 1. Menu closed before hover poll sees pointer outside (even at 0s)
        widget = self._make_mock_widget("codex")
        widget.rotate_interval_seconds = 0
        widget._hovered = True
        widget._menu_open = True
        widget.root.winfo_pointerxy.return_value = (500, 500)
        widget._menu_closed()
        self.assertFalse(widget._hovered)
        self.assertEqual(widget.active_provider, "codex")
        widget._update_hover()
        self.assertEqual(widget.active_provider, "codex")

        # 2. Locked right-click drag released outside before hover poll sees leave (even at 0s)
        widget = self._make_mock_widget("codex")
        widget.rotate_interval_seconds = 0
        widget.movement_locked.get.return_value = True
        widget._hovered = True
        widget._mouse_events.put(("down", 120, 120))
        widget._mouse_events.put(("move", 500, 500))
        widget._mouse_events.put(("up", 500, 500))
        widget.root.winfo_pointerxy.return_value = (500, 500)
        widget._drain_mouse_events()
        self.assertFalse(widget._hovered)
        self.assertIsNone(widget.drag_origin)
        self.assertEqual(widget.active_provider, "codex")
        widget._update_hover()
        self.assertEqual(widget.active_provider, "codex")

        # 3. Reset result arrives before hover poll sees pointer outside (even at 0s)
        widget = self._make_mock_widget("codex")
        widget.rotate_interval_seconds = 0
        widget._hovered = True
        widget.resetting = True
        widget.root.winfo_pointerxy.return_value = (500, 500)
        widget.reset_results.put(("ok", "nothingToReset"))
        with (
            mock.patch.object(codex_settings, "save_pending_reset"),
            mock.patch.object(ai_widget.messagebox, "showinfo"),
            mock.patch.object(widget, "_refresh_provider"),
        ):
            widget._drain_reset_results()
        self.assertFalse(widget._hovered)
        self.assertFalse(widget.resetting)
        self.assertEqual(widget.active_provider, "codex")
        widget._update_hover()
        self.assertEqual(widget.active_provider, "codex")

        # 4. Auto-rotate tick fires right after pointer enters widget before hover poll
        widget = self._make_mock_widget("codex")
        widget._hovered = False
        widget.root.winfo_pointerxy.return_value = (120, 120)
        widget._auto_rotate_tick()
        self.assertTrue(widget._hovered)
        self.assertEqual(widget.active_provider, "codex")

        # 5. Pending right-button down in queue prevents hover poll from switching on drag start
        widget = self._make_mock_widget("codex")
        widget.rotate_interval_seconds = 0
        widget._hovered = True
        widget._right_captured = True
        widget._mouse_events.put(("down", 120, 120))
        widget.root.winfo_pointerxy.return_value = (500, 500)
        widget._update_hover()
        self.assertIsNotNone(widget.drag_origin)
        self.assertEqual(widget.active_provider, "codex")

        # 6. Locked drag released inside widget, then pointer leaves before queue drains -> switches once
        widget = self._make_mock_widget("codex")
        widget.rotate_interval_seconds = 0
        widget.movement_locked.get.return_value = True
        widget._hovered = True
        widget._mouse_events.put(("down", 120, 120))
        widget._mouse_events.put(("move", 500, 500))
        widget._mouse_events.put(("up", 120, 120))
        widget.root.winfo_pointerxy.return_value = (500, 500)
        widget._drain_mouse_events()
        self.assertFalse(widget._hovered)
        self.assertIsNone(widget.drag_origin)
        self.assertEqual(widget.active_provider, "gemini")

        # 7. Auto-rotate tick draining a drag-release-inside + leave switches only once
        widget = self._make_mock_widget("codex")
        widget.rotate_interval_seconds = 10
        widget.movement_locked.get.return_value = True
        widget._hovered = True
        widget._mouse_events.put(("down", 120, 120))
        widget._mouse_events.put(("move", 500, 500))
        widget._mouse_events.put(("up", 120, 120))
        widget.root.winfo_pointerxy.return_value = (500, 500)
        widget._auto_rotate_tick()
        self.assertFalse(widget._hovered)
        self.assertEqual(widget.active_provider, "gemini")
        self.assertIsNotNone(widget._rotate_after_id)

        # 8. Two queued drags (first released inside, second released outside) keep provider unchanged
        widget = self._make_mock_widget("codex")
        widget.rotate_interval_seconds = 0
        widget.movement_locked.get.return_value = True
        widget._hovered = True
        widget._mouse_events.put(("down", 120, 120))
        widget._mouse_events.put(("move", 500, 500))
        widget._mouse_events.put(("up", 120, 120))
        widget._mouse_events.put(("down", 120, 120))
        widget._mouse_events.put(("move", 500, 500))
        widget._mouse_events.put(("up", 500, 500))
        widget.root.winfo_pointerxy.return_value = (500, 500)
        widget._drain_mouse_events()
        self.assertFalse(widget._hovered)
        self.assertIsNone(widget.drag_origin)
        self.assertEqual(widget.active_provider, "codex")

    def test_combined_widget_passes_middle_button_events_through(self):
        import ctypes
        from common.widget_base import _MouseHookData

        widget = self._make_mock_widget("codex")
        widget._input_api = mock.Mock()
        widget._input_api.CallNextHookEx.return_value = 42
        widget._input_api.IsWindowVisible.return_value = 1
        widget._input_hwnd = 1
        widget._right_captured = False
        widget._menu_open = False

        def rectangle(_hwnd, pointer):
            pointer._obj.left, pointer._obj.top = 100, 100
            pointer._obj.right, pointer._obj.bottom = 378, 138
            return 1

        widget._input_api.GetWindowRect.side_effect = rectangle
        data = _MouseHookData()
        data.pt.x, data.pt.y = 120, 120
        self.assertEqual(widget._mouse_hook(0, 0x207, ctypes.addressof(data)), 42)
        self.assertEqual(widget._mouse_hook(0, 0x208, ctypes.addressof(data)), 42)
        self.assertTrue(widget._mouse_events.empty())
        self.assertEqual(widget.active_provider, "codex")


@unittest.skipUnless(os.name == "nt", "Requires Windows Tk")
class CombinedWidgetUITests(unittest.TestCase):
    def test_unified_usage_colors_and_constant_width_across_provider_switches(self):
        enable_dpi_awareness()
        load_bundled_fonts()
        widget = _build_headless_widget("codex")
        try:
            widget.root.after_idle = lambda cb: cb()
            codex_weekly_only = _make_codex_snapshot(week_pct=30, weekly_only=True)
            gemini_snap = _make_gemini_snapshot(five_pct=40, week_pct=85)
            widget.providers["codex"].snapshot = codex_weekly_only
            widget.providers["gemini"].snapshot = gemini_snap

            widget._render_active_provider()
            full_width = widget._content_width
            self.assertGreaterEqual(full_width, WINDOW_WIDTH)
            self.assertFalse(bool(widget.five_section.winfo_manager()))
            self.assertEqual(widget.header.pack_slaves(), [
                widget.logo_label, widget.five_hour_gap, widget.week_section,
            ])
            self.assertEqual(widget.five_hour_gap.winfo_reqwidth(), widget.five_section.winfo_reqwidth())
            self.assertEqual(widget.week_title.cget("fg"), usage_color(30))
            self.assertEqual(widget.week_label.cget("fg"), usage_color(30))

            widget._show_provider("gemini")
            self.assertTrue(bool(widget.five_section.winfo_manager()))
            self.assertFalse(bool(widget.five_hour_gap.winfo_manager()))
            self.assertEqual(widget._content_width, full_width)
            self.assertEqual(widget.five_title.cget("fg"), usage_color(40))
            self.assertEqual(widget.five_label.cget("text"), "40%")
            self.assertEqual(widget.five_label.cget("fg"), usage_color(40))
            self.assertEqual(widget.week_title.cget("fg"), usage_color(85))
            self.assertEqual(widget.week_label.cget("text"), "85%")
            self.assertEqual(widget.week_label.cget("fg"), usage_color(85))

            widget.providers["gemini"].snapshot = _make_gemini_snapshot(five_pct=None)
            widget._render_active_provider()
            self.assertEqual(widget.header.pack_slaves(), [widget.logo_label, widget.week_section])
            weekly_width = widget._content_width
            self.assertLess(weekly_width, full_width)
            widget._show_provider("codex")
            self.assertEqual(widget._content_width, weekly_width)
            widget._show_provider("gemini")

            # None values fall back to TEXT.
            widget.providers["gemini"].snapshot = gemini_usage.UsageSnapshot(
                plan="Google AI Pro",
                account_email=None,
                five_hour=None,
                seven_day=None,
                claude_gpt_five_hour=None,
                claude_gpt_seven_day=None,
                credit_balance=None,
                fetched_at=1_000_000.0,
            )
            widget._render_active_provider()
            self.assertEqual(widget.five_title.cget("fg"), TEXT)
            self.assertEqual(widget.five_label.cget("fg"), TEXT)
            self.assertEqual(widget.week_title.cget("fg"), TEXT)
            self.assertEqual(widget.week_label.cget("fg"), TEXT)
        finally:
            widget.root.destroy()

    def test_restoring_weekly_right_edge_starts_at_logo_width(self):
        enable_dpi_awareness()
        load_bundled_fonts()
        widget = _build_headless_widget("codex")
        try:
            self.assertEqual(widget.header.pack_slaves(), [widget.logo_label])
            self.assertLess(widget._content_width, WINDOW_WIDTH)
            weekly_snapshot = _make_codex_snapshot(weekly_only=True)
            widget.providers["codex"].snapshot = weekly_snapshot
            widget._render_active_provider()
            weekly_width = widget._content_width
            widget.providers["codex"].snapshot = None
            widget._render_active_provider()

            right, bottom = widget.root.winfo_screenwidth(), widget.root.winfo_screenheight()
            work_area = (0, 0, right, bottom)
            widget.settings.x = right - weekly_width
            widget.settings.y = 24
            with mock.patch("common.widget_base.monitor_work_area", return_value=work_area):
                widget.root.overrideredirect(True)
                widget._restore_position()
                widget.root.deiconify()
                widget.root.update_idletasks()
                self.assertEqual(widget.root.winfo_x(), widget.settings.x)
                widget.providers["codex"].refreshing = True
                widget._render_active_provider()
                widget.root.update_idletasks()
                self.assertEqual(widget.header.pack_slaves(), [widget.logo_label, widget.loading_section])
                self.assertIsNotNone(widget._loading_after_id)
                self.assertLess(widget._content_width, weekly_width)
                self.assertEqual(widget.root.winfo_x(), widget.settings.x)
                widget.providers["codex"].refreshing = False
                widget.providers["codex"].snapshot = weekly_snapshot
                widget._render_active_provider()
                widget.root.update_idletasks()
                self.assertEqual(widget.header.pack_slaves(), [widget.logo_label, widget.week_section])
                self.assertIsNone(widget._loading_after_id)
                self.assertEqual(widget.root.winfo_x(), widget.settings.x)
                self.assertEqual(widget._content_width, weekly_width)
        finally:
            widget.root.destroy()

    def test_shared_menu_shows_current_values_and_labels_fit(self):
        enable_dpi_awareness()
        load_bundled_fonts()
        widget = _build_headless_widget("codex")
        try:
            widget.transparency.set(70)
            widget.hover_transparency.set(50)
            widget._on_menu_opening()
            labels = [entry.get("label", "") for entry in widget.menu.entries]
            self.assertIn("마우스를 올리면 투명도 50%", labels)
            self.assertFalse([label for label in labels if label.startswith("전환")])
            widget.menu.show(100, 100)
            scale_entries = [
                entry for entry in widget.menu.entries if entry["kind"] == "scale"
            ]
            self.assertEqual(len(scale_entries), 1)
            self.assertEqual(scale_entries[0]["value_widget"].cget("text"), "70%")
            self.assertEqual(scale_entries[0]["resolution"], 10)
            widget.menu.close()

            for title, label in (
                (widget.five_title, widget.five_label),
                (widget.week_title, widget.week_label),
            ):
                label.configure(text="100%")
                widget.root.update_idletasks()
                self.assertLessEqual(
                    title.winfo_reqwidth() + label.winfo_reqwidth(),
                    int(label.master.cget("width")),
                )
            for label, sample in (
                (widget.reset_compact, "4h 58m"),
                (widget.week_reset, "6d 23h"),
            ):
                label.configure(text=sample)
                widget.root.update_idletasks()
                self.assertLessEqual(
                    label.winfo_reqwidth(),
                    int(label.master.cget("width")),
                )
        finally:
            widget.root.destroy()

    def test_details_window_shows_each_service_and_toggles_it(self):
        enable_dpi_awareness()
        load_bundled_fonts()
        widget = _build_headless_widget("codex")
        try:
            widget.providers["codex"].snapshot = _make_codex_snapshot()
            widget.providers["gemini"].snapshot = _make_gemini_snapshot()
            widget.providers["claude"].snapshot = _make_claude_snapshot()
            widget._open_details()
            widget.root.update_idletasks()
            cards = widget.details.cards

            def info(key):
                return {label.cget("text"): value.cget("text") for label, value in cards[key].info}

            def usage(key):
                return {row.label.cget("text"): row.percent.cget("text") for row in cards[key].usage}

            self.assertEqual(info("codex")["계정"], "codex@example.com")
            self.assertEqual(info("codex")["크레딧"], "42.50")
            self.assertEqual(info("codex")["요금제"], "Plus")
            self.assertEqual(usage("codex"), {"5시간": "25%", "주간": "60%"})
            self.assertEqual(usage("gemini")["Claude·GPT 주간"], "50%")
            self.assertEqual(info("claude")["요금제"], "Pro")
            self.assertEqual(usage("claude"), {"5시간": "7%", "주간": "2%"})
            self.assertEqual(cards["claude"].status.cget("text"), "정상")

            cards["claude"].switch.toggle()
            self.assertEqual(widget.settings.enabled_providers, ("codex", "gemini"))
            self.assertEqual(cards["claude"].status.cget("text"), "꺼짐")
            self.assertFalse(cards["claude"].body.winfo_manager())
            cards["gemini"].switch.toggle()
            self.assertFalse(cards["codex"].switch.enabled)
            cards["codex"].switch.toggle()
            self.assertEqual(widget.settings.enabled_providers, ("codex",))

            widget.details.close()
            self.assertIs(widget._dialog_parent(), widget.root)
        finally:
            widget.root.destroy()

    def test_hover_transparency_is_applied_exactly_and_saved(self):
        widget = _build_headless_widget("codex")
        try:
            widget.transparency.set(30)
            widget._hovered = True
            with mock.patch.object(widget, "_set_window_alpha") as set_alpha:
                for hover, alpha in ((80, 0.2), (10, 0.9), (0, 1.0)):
                    widget.hover_transparency.set(hover)
                    widget._set_hover_transparency(hover)
                    self.assertAlmostEqual(set_alpha.call_args.args[0], alpha)
                widget.details.display.slider.set_value(47)
                self.assertEqual(widget.hover_transparency.get(), 50)
                self.assertEqual(widget.details.display.value.cget("text"), "50%")
                self.assertAlmostEqual(set_alpha.call_args.args[0], 0.5)
                widget.details.display.slider.set_value(130)
                self.assertEqual(widget.hover_transparency.get(), 100)
                widget.details.display.switch.toggle()
                self.assertFalse(widget.hover_transparency_enabled.get())
                self.assertAlmostEqual(set_alpha.call_args.args[0], 0.7)
            widget.hover_transparency.set(20)
            with mock.patch.object(widget, "_save_widget_settings") as save:
                widget._save_preferences()
            self.assertEqual(save.call_args.args[0].hover_transparency, 20)
        finally:
            widget.root.destroy()

    def test_rotate_interval_is_set_by_slider_or_typed_number(self):
        widget = _build_headless_widget("codex")
        try:
            display = widget.details.display
            entry, slider = display.interval, display.interval_slider
            self.assertEqual(entry.get(), "10")

            slider.set_value(17.4)
            self.assertEqual((entry.get(), widget.rotate_interval_seconds), ("17", 17))
            slider.set_value(500)
            self.assertEqual(widget.rotate_interval_seconds, 60)

            def type_number(text):
                entry.delete(0, "end")
                entry.insert(0, text)

            # Typing applies only once it is finished, and may go past the slider's end.
            type_number("300")
            self.assertEqual(widget.rotate_interval_seconds, 60)
            entry.commit()
            self.assertEqual(widget.rotate_interval_seconds, 300)
            slider._increase(None)
            self.assertEqual(widget.rotate_interval_seconds, 300)

            type_number("9999")
            entry.commit()
            self.assertEqual((entry.get(), widget.rotate_interval_seconds), ("3600", 3600))
            type_number("")
            entry.commit()
            self.assertEqual((entry.get(), widget.rotate_interval_seconds), ("3600", 3600))
            for rejected in ("-5", "1.5", "십", "12345"):
                type_number(rejected)
                self.assertNotEqual(entry.get(), rejected)

            # Closing the window keeps a number that was still being typed.
            type_number("25")
            widget.details.close()
            with mock.patch.object(widget, "_save_widget_settings") as save:
                widget._save_preferences()
            self.assertEqual(save.call_args.args[0].rotate_interval_seconds, 25)
        finally:
            widget.root.destroy()

    def test_codex_reset_credit_unverified_account_archives_pending_reset(self):
        widget = _build_headless_widget("codex")
        try:
            with tempfile.TemporaryDirectory() as temp:
                fake_settings = Path(temp) / "settings.json"
                with mock.patch.object(codex_settings, "settings_path", return_value=fake_settings):
                    pending = codex_settings.PendingReset("req-1", r"C:\old\codex.exe", "cred-1")
                    codex_settings.save_pending_reset(pending)
                    widget.pending_reset = pending
                    widget.resetting = True
                    widget.reset_results.put(
                        ("error", codex_usage.ResetAccountUnverifiedError("계정 확인 불가"))
                    )
                    with (
                        mock.patch.object(ai_widget.messagebox, "askyesno", return_value=True),
                        mock.patch.object(widget, "_refresh_provider") as refresh_mock,
                    ):
                        widget._drain_reset_results()
                    self.assertIsNone(widget.pending_reset)
                    self.assertIsNone(codex_settings.load_pending_reset())
                    refresh_mock.assert_called_once_with("codex")
        finally:
            widget.root.destroy()


if __name__ == "__main__":
    unittest.main()
