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
for _path in (str(_REPO_ROOT), str(_WIDGET_DIR), str(_CODEX_DIR), str(_GEMINI_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import ai_settings
import ai_widget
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
    widget.hover_transparency_enabled = tk.BooleanVar(master=widget.root, value=True)
    widget.always_on_top = tk.BooleanVar(master=widget.root, value=True)
    widget.autostart = tk.BooleanVar(master=widget.root, value=False)
    widget.active_provider = active_provider
    widget.rotate_interval_seconds = 10
    widget.rotate_step = tk.IntVar(master=widget.root, value=ai_settings.ROTATE_INTERVALS.index(10))
    widget._rotate_after_id = None
    widget.providers = {key: _ProviderRuntime(key=key) for key in ("codex", "gemini")}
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

        rejected_interval = validate_settings({"rotate_interval_seconds": 12})
        self.assertEqual(rejected_interval.rotate_interval_seconds, DEFAULT_ROTATE_INTERVAL)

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
                rotate_interval_seconds=3,
            )
            save_settings_to_path(expected, path)
            self.assertEqual(load_settings_from_path(path), expected)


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
        widget._suppress_leave_switch = False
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
        widget.rotate_step = mock.Mock()
        widget.rotate_step.get.return_value = ai_settings.ROTATE_INTERVALS.index(10)
        widget._rotate_after_id = None
        widget._drain_results_after_id = None
        widget.providers = {key: _ProviderRuntime(key=key) for key in ("codex", "gemini")}
        widget.provider_results = queue.Queue()
        widget.menus = {"codex": mock.Mock(open=False), "gemini": mock.Mock(open=False)}
        widget._menu_indices = {
            "codex": {
                "refresh": 1,
                "connection_status": 2,
                "account": 4,
                "plan": 5,
                "reset_count": 6,
                "reset_use": 7,
                "rotate_interval": 10,
            },
            "gemini": {
                "refresh": 1,
                "connection_status": 2,
                "account": 4,
                "plan": 5,
                "claude_5h": 6,
                "claude_7d": 7,
                "rotate_interval": 10,
            },
        }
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
        widget._logos = {"codex": "codex-img", "gemini": "gemini-img"}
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
        widget.switch_provider("gemini", manual=True)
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

    def test_manual_switch_auto_rotate_pause_resume_and_interval_cycle(self):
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

        # Manual switch resets rotate timer and schedules settings save.
        widget.switch_provider(manual=True)
        self.assertEqual(widget.active_provider, "codex")
        self.assertIsNotNone(widget._settings_after_id)

        # Slider steps map to 0(끄기), 1초, 3초, 5초, 10초, 30초.
        expected_labels = ["끄기", "1초", "3초", "5초", "10초", "30초"]
        for step, (seconds, label) in enumerate(zip(ai_settings.ROTATE_INTERVALS, expected_labels)):
            self.assertEqual(widget._format_rotate_step(step), label)
            widget._set_rotate_step(step)
            self.assertEqual(widget.rotate_interval_seconds, seconds)
            if seconds == 0:
                self.assertFalse(widget._can_auto_rotate())
            else:
                self.assertTrue(widget._can_auto_rotate())
                widget.root.after.assert_any_call(seconds * 1000, widget._auto_rotate_tick)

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
        self.assertEqual(widget.active_provider, "codex")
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

        # Manual switch while hovered suppresses immediate flip-back on leave
        widget = self._make_mock_widget("codex")
        widget._hovered = True
        widget._on_hover_changed(True)
        widget.switch_provider("gemini", manual=True)
        self.assertEqual(widget.active_provider, "gemini")
        widget._hovered = False
        widget._on_hover_changed(False)
        self.assertEqual(widget.active_provider, "gemini")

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

            widget.switch_provider("gemini", manual=True)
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
            widget.switch_provider("codex", manual=True)
            self.assertEqual(widget._content_width, weekly_width)
            widget.switch_provider("gemini", manual=True)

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

    def test_shared_transparency_scale_syncs_across_both_menus_and_labels_fit(self):
        enable_dpi_awareness()
        load_bundled_fonts()
        widget = _build_headless_widget("codex")
        try:
            widget.transparency.set(70)
            widget.rotate_step.set(2)  # 3초
            widget.menus["gemini"].show(100, 100)
            scale_entries = [
                entry for entry in widget.menus["gemini"].entries if entry["kind"] == "scale"
            ]
            self.assertEqual(len(scale_entries), 2)
            self.assertEqual(scale_entries[0]["value_widget"].cget("text"), "3초")
            self.assertEqual(scale_entries[1]["value_widget"].cget("text"), "70%")
            self.assertEqual(scale_entries[1]["resolution"], 10)
            widget.menus["gemini"].close()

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
