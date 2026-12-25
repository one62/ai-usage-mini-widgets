import email.message
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock


_WIDGET_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = _WIDGET_DIR.parent
for _path in (str(_REPO_ROOT), str(_WIDGET_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import claude_usage
from claude_settings import settings_path
from claude_usage import (
    AuthRequiredError,
    ClaudeUsageClient,
    Credentials,
    LimitWindow,
    RateLimitedError,
    UsageError,
    UsageSnapshot,
    parse_usage,
    read_credentials,
)
from claude_widget import UsageWidget


NOW = 1_800_000_000
TOKEN = "test-token-value"


def credentials(token=TOKEN, *, expires_at=NOW + 86_400, account="a"):
    return Credentials(token, expires_at, "Pro", (account, "org"))


def payload(five=10, week=20, five_reset="2027-01-15T12:00:00+00:00"):
    return {
        "five_hour": {"utilization": five, "resets_at": five_reset},
        "seven_day": {"utilization": week, "resets_at": "2027-01-20T00:00:00+00:00"},
    }


def http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(claude_usage.USAGE_URL, code, "error", headers, io.BytesIO(b"{}"))


class ReadCredentialsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / ".credentials.json"

    def write(self, oauth):
        self.path.write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")

    def test_reads_login_and_hides_token_from_repr(self):
        self.write(
            {
                "accessToken": TOKEN,
                "expiresAt": NOW * 1000,
                "subscriptionType": "max",
                "rateLimitTier": "default_claude_max_20x",
                "accountUuid": "a",
                "organizationUuid": "o",
            }
        )
        before = self.path.read_bytes()
        result = read_credentials(self.path)
        self.assertEqual(result.access_token, TOKEN)
        self.assertEqual(result.expires_at, NOW)
        self.assertEqual(result.plan, "Max 20x")
        self.assertEqual(result.account_key, ("a", "o"))
        self.assertNotIn(TOKEN, repr(result))
        self.assertEqual(self.path.read_bytes(), before)

    def test_plan_without_multiplier(self):
        self.write({"accessToken": TOKEN, "subscriptionType": "pro", "rateLimitTier": "default_claude_ai"})
        self.assertEqual(read_credentials(self.path).plan, "Pro")

    def test_missing_file_or_token_requires_login(self):
        with self.assertRaises(AuthRequiredError):
            read_credentials(self.path)
        self.write({"accessToken": " "})
        with self.assertRaises(AuthRequiredError):
            read_credentials(self.path)

    def test_partially_written_file_is_retryable(self):
        self.path.write_text('{"claudeAiOauth": {"accessToken": "te', encoding="utf-8")
        with self.assertRaises(UsageError) as caught:
            read_credentials(self.path)
        self.assertNotIsInstance(caught.exception, AuthRequiredError)

    def test_config_dir_override(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.path.parent)}):
            self.assertEqual(claude_usage.credentials_path(), self.path)


class ParseUsageTests(unittest.TestCase):
    def test_parses_windows(self):
        result = parse_usage(payload(2.1, 0), plan="Pro", fetched_at=NOW)
        self.assertEqual(result.five_hour, LimitWindow(3, 1_800_014_400))
        self.assertEqual(result.seven_day.used_percent, 0)

    def test_percent_ignores_float_noise_and_is_clamped(self):
        result = parse_usage(payload(28.000000000000004, 140), plan="Pro", fetched_at=NOW)
        self.assertEqual(result.five_hour.used_percent, 28)
        self.assertEqual(result.seven_day.used_percent, 100)

    def test_accepts_zulu_and_missing_reset(self):
        zulu = parse_usage(payload(five_reset="2027-01-15T12:00:00Z"), plan="Pro", fetched_at=NOW)
        self.assertEqual(zulu.five_hour.resets_at, 1_800_014_400)
        missing = parse_usage(payload(five_reset=None), plan="Pro", fetched_at=NOW)
        self.assertIsNone(missing.five_hour.resets_at)

    def test_one_missing_window_is_allowed_but_not_both(self):
        result = parse_usage({**payload(), "five_hour": None}, plan="Pro", fetched_at=NOW)
        self.assertIsNone(result.five_hour)
        for broken in ({}, [], {"five_hour": {"utilization": "10"}}, {"seven_day": {"utilization": True}}):
            with self.subTest(broken=broken), self.assertRaises(UsageError):
                parse_usage(broken, plan="Pro", fetched_at=NOW)


class RequestTests(unittest.TestCase):
    def request(self, **opener):
        with mock.patch.object(claude_usage._OPENER, "open", **opener) as opened:
            try:
                return claude_usage._request_usage(TOKEN, 5), opened
            finally:
                self.opened = opened

    def test_sends_token_only_in_header_to_anthropic(self):
        result, opened = self.request(return_value=io.BytesIO(json.dumps(payload()).encode()))
        self.assertEqual(result, payload())
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.anthropic.com/api/oauth/usage")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertNotIn(TOKEN, request.full_url)

    def test_maps_http_errors(self):
        for code, expected in ((401, AuthRequiredError), (403, AuthRequiredError), (429, RateLimitedError), (500, UsageError)):
            with self.subTest(code=code), self.assertRaises(UsageError) as caught:
                self.request(side_effect=http_error(code))
            self.assertIs(type(caught.exception), expected)
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_retry_after(self):
        with self.assertRaises(RateLimitedError) as caught:
            self.request(side_effect=http_error(429, "471"))
        self.assertEqual(caught.exception.retry_after, 471)
        for value in (None, "0", "nan", "soon"):
            with self.subTest(value=value):
                self.assertIsNone(claude_usage._retry_after_seconds(value, NOW))

    def test_network_failure_and_invalid_body(self):
        for error in (urllib.error.URLError("offline"), TimeoutError(), http.client.IncompleteRead(b"")):
            with self.subTest(error=error), self.assertRaises(UsageError):
                self.request(side_effect=error)
        with self.assertRaises(UsageError):
            self.request(return_value=io.BytesIO(b"<html>"))

    def test_redirects_are_not_followed(self):
        self.assertIsNone(claude_usage._NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com"))


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.client = ClaudeUsageClient()
        self.now = NOW
        self.login = credentials()
        self.request = self.patch("_request_usage", return_value=payload())
        self.patch("read_credentials", side_effect=lambda: self.login)
        clock = mock.patch.object(claude_usage.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def patch(self, name, **options):
        patcher = mock.patch.object(claude_usage, name, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_requests_once_per_fifteen_minutes(self):
        for minute in range(15):
            self.now = NOW + minute * 60
            self.client.query()
        self.assertEqual(self.request.call_count, 1)
        self.now = NOW + 15 * 60
        self.assertEqual(self.client.query().fetched_at, self.now)
        self.assertEqual(self.request.call_count, 2)

    def test_manual_refresh_is_limited_to_once_a_minute(self):
        self.client.query()
        self.now += 59
        self.client.query(force=True)
        self.assertEqual(self.request.call_count, 1)
        self.now += 1
        self.client.query(force=True)
        self.assertEqual(self.request.call_count, 2)

    def test_window_reset_requests_again_only_once(self):
        self.request.return_value = payload(five_reset="2027-01-15T08:05:00+00:00")  # NOW + 300
        self.client.query()
        self.now = NOW + 299
        self.client.query()
        self.assertEqual(self.request.call_count, 1)
        self.now = NOW + 300
        self.client.query()
        self.now = NOW + 360
        self.client.query()
        self.assertEqual(self.request.call_count, 2)

    def test_rate_limit_keeps_last_value_and_backs_off(self):
        first = self.client.query()
        self.request.side_effect = RateLimitedError("limited")
        self.now += 15 * 60
        for wait in (5, 15, 30, 60, 60):
            calls = self.request.call_count
            self.assertIs(self.client.query(), first)
            self.assertEqual(self.request.call_count, calls + 1)
            self.now += wait * 60 - 1
            self.assertIs(self.client.query(force=True), first)
            self.assertEqual(self.request.call_count, calls + 1)
            self.now += 1

    def test_retry_after_is_honored_up_to_an_hour(self):
        self.request.side_effect = RateLimitedError("limited", 900)
        with self.assertRaises(RateLimitedError):
            self.client.query()
        self.assertEqual(self.client._wait_until, NOW + 900)
        self.now += 900
        self.request.side_effect = RateLimitedError("limited", 1e9)
        with self.assertRaises(RateLimitedError):
            self.client.query()
        self.assertEqual(self.client._wait_until, self.now + 3600)

    def test_expired_token_is_never_sent_and_recovers(self):
        self.login = credentials(expires_at=NOW)
        with self.assertRaises(AuthRequiredError):
            self.client.query()
        self.request.assert_not_called()
        self.login = credentials("renewed")
        self.client.query()
        self.request.assert_called_once_with("renewed", 15.0)

    def test_rejected_token_is_not_resent_until_renewed(self):
        self.request.side_effect = AuthRequiredError("rejected")
        for _ in range(3):
            with self.assertRaises(AuthRequiredError):
                self.client.query()
            self.now += 60
        self.assertEqual(self.request.call_count, 1)
        self.request.side_effect = None
        self.login = credentials("renewed")
        self.assertEqual(self.client.query().five_hour.used_percent, 10)

    def test_account_switch_drops_previous_usage(self):
        self.client.query()
        self.login = credentials("other", account="b")
        self.request.side_effect = UsageError("offline")
        with self.assertRaises(UsageError):
            self.client.query()


class WidgetTests(unittest.TestCase):
    def widget(self):
        widget = UsageWidget.__new__(UsageWidget)
        widget._force_next_query = False
        for name in (
            "menu five_title five_label reset_compact five_meter week_title week_label week_reset week_meter"
        ).split():
            setattr(widget, name, mock.Mock())
        widget.plan_index, widget.fetched_index = 3, 4
        widget._set_metric_layout = mock.Mock()
        widget._render_metric_window = mock.Mock()
        return widget

    def test_manual_refresh_forces_only_the_next_query(self):
        widget = self.widget()
        widget.refreshing = False
        widget.refresh = mock.Mock()
        widget._refresh_now()
        widget.refresh.assert_called_once_with()
        with mock.patch("claude_widget.query_usage") as query:
            widget._query_usage()
            widget._query_usage()
        self.assertEqual([call.kwargs["force"] for call in query.call_args_list], [True, False])

    def test_manual_refresh_is_ignored_while_refreshing(self):
        widget = self.widget()
        widget.refreshing = True
        widget.refresh = mock.Mock()
        widget._refresh_now()
        widget.refresh.assert_not_called()
        self.assertFalse(widget._force_next_query)

    def test_render_updates_metrics_and_menu(self):
        widget = self.widget()
        widget._render(UsageSnapshot("Pro", LimitWindow(3, NOW), LimitWindow(7, None), NOW))
        widget._set_metric_layout.assert_called_once_with(five_hour=True, weekly=True)
        five, week = (call.kwargs for call in widget._render_metric_window.call_args_list)
        self.assertEqual((five["used_percent"], week["used_percent"]), (3, 7))
        labels = {call.args[0]: call.kwargs["label"] for call in widget.menu.entryconfigure.call_args_list}
        self.assertEqual(labels[3], "요금제: Pro")
        self.assertRegex(labels[4], r"^마지막 조회: \d\d:\d\d$")

    def test_only_login_errors_skip_retry(self):
        widget = self.widget()
        self.assertTrue(widget._is_non_retryable_fetch_error(AuthRequiredError("")))
        self.assertFalse(widget._is_non_retryable_fetch_error(RateLimitedError("")))

    def test_settings_are_separate_from_other_widgets(self):
        self.assertEqual(settings_path().parent.name, "ClaudeUsageMini")


if __name__ == "__main__":
    unittest.main()
