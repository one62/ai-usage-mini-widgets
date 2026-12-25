"""Small always-on-top Windows widget for Claude plan usage."""

from __future__ import annotations

import sys
import webbrowser
from datetime import datetime
from pathlib import Path

_WIDGET_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _WIDGET_DIR.parent
for _path in (str(_REPO_ROOT), str(_WIDGET_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from claude_settings import load_settings, save_settings
from claude_usage import AuthRequiredError, UsageSnapshot, query_usage
from common.widget_base import (
    MUTED,
    PopupMenu,
    TEXT,
    BaseUsageWidget,
    reset_short,
    run_single_instance,
)


RUN_VALUE = "ClaudeUsageWidget"
USAGE_PAGE_URL = "https://claude.ai/settings/usage"


class UsageWidget(BaseUsageWidget):
    APP_TITLE = "Claude Usage"
    RUN_VALUE = RUN_VALUE

    def __init__(self) -> None:
        self._force_next_query = False
        self._init_base(script_path=Path(__file__).resolve().with_name("widget.py"))
        self._build()
        self._finalize_init()

    def _load_widget_settings(self):
        return load_settings()

    def _save_widget_settings(self, settings) -> None:
        save_settings(settings)

    def _refresh_now(self) -> None:
        if not self._can_start_refresh():
            return
        self._force_next_query = True
        self.refresh()

    def _query_usage(self, timeout: float = 18.0) -> UsageSnapshot:
        force, self._force_next_query = self._force_next_query, False
        return query_usage(timeout=timeout, force=force)

    def _is_non_retryable_fetch_error(self, exc: Exception) -> bool:
        return isinstance(exc, AuthRequiredError)

    def _open_app(self) -> None:
        # Only Claude Code can renew the login, so explain that instead of opening a page.
        self._show_last_error()

    def _open_usage_page(self) -> None:
        webbrowser.open(USAGE_PAGE_URL)

    def _build(self) -> None:
        logo_path = Path(__file__).resolve().parent / "assets" / "claude-logo.png"
        self._build_header_shell(
            logo_path=logo_path,
            five_fg=TEXT,
            week_fg=TEXT,
        )

        self.menu = PopupMenu(self.root, self._menu_closed, reserve_indicator_space=True)
        self.menu.add_command(label="지금 새로고침", command=self._refresh_now)
        self.menu.add_command(
            label="연결 상태: 확인 전",
            command=self._on_connection_status_click,
            state="disabled",
        )
        self.connection_status_index = self.menu.index("end")
        self.menu.add_separator()
        self.menu.add_info(label="요금제: —")
        self.plan_index = self.menu.index("end")
        self.menu.add_info(label="마지막 조회: —")
        self.fetched_index = self.menu.index("end")
        self.menu.add_separator()
        self._add_common_preference_menu_items(self.menu)
        self.menu.add_separator()
        self.menu.add_command(label="Claude 사용량 페이지 열기", command=self._open_usage_page)
        self.menu.add_command(label="종료", command=self._exit_by_user)
        self._fit_content_width(min_width=0)

    def _update_time_labels(self) -> None:
        snapshot = self.snapshot
        if snapshot is None:
            return
        five, week = snapshot.five_hour, snapshot.seven_day
        self.reset_compact.configure(text=reset_short(five.resets_at if five else None), fg=MUTED)
        self.week_reset.configure(
            text=reset_short(week.resets_at if week else None, weekly=True), fg=MUTED
        )

    def _render(self, snapshot: UsageSnapshot) -> None:
        five, week = snapshot.five_hour, snapshot.seven_day
        self._set_metric_layout(five_hour=five is not None, weekly=True)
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
        self.menu.entryconfigure(self.plan_index, label=f"요금제: {snapshot.plan}")
        self.menu.entryconfigure(
            self.fetched_index,
            label=f"마지막 조회: {datetime.fromtimestamp(snapshot.fetched_at):%H:%M}",
        )


def main() -> None:
    run_single_instance(
        r"Local\ClaudeUsageMiniWidget",
        "Claude 사용량 위젯",
        lambda: UsageWidget().run(),
    )


if __name__ == "__main__":
    main()
