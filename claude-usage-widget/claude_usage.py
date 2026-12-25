"""Read Claude plan usage with the login that Claude Code keeps on this computer.

The token is only read: Claude Code owns refreshing it, and it is never stored or logged here.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any


USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
OAUTH_BETA = "oauth-2025-04-20"
CACHE_TTL_SECONDS = 15 * 60
MANUAL_REFRESH_SECONDS = 60
REJECTED_TOKEN_WAIT_SECONDS = 15 * 60
RATE_LIMIT_WAITS = (5 * 60, 15 * 60, 30 * 60, 60 * 60)
_MAX_RESPONSE_BYTES = 1024 * 1024


class UsageError(RuntimeError):
    """Raised when Claude usage cannot be read."""


class AuthRequiredError(UsageError):
    """Raised when the Claude Code login is missing, expired, or rejected."""


class RateLimitedError(UsageError):
    """Raised while the usage API asks clients to wait."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Credentials:
    access_token: str = field(repr=False)
    expires_at: float | None
    plan: str
    account_key: tuple[str, str] | None


@dataclass(frozen=True)
class LimitWindow:
    used_percent: int
    resets_at: int | None


@dataclass(frozen=True)
class UsageSnapshot:
    plan: str
    five_hour: LimitWindow | None
    seven_day: LimitWindow | None
    fetched_at: int


def credentials_path() -> Path:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config_dir).expanduser() if config_dir else Path.home() / ".claude"
    return base / ".credentials.json"


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _plan_label(subscription: object, tier: object) -> str:
    name = _text(subscription)
    if name is None:
        return "—"
    label = name[0].upper() + name[1:]
    multiplier = (_text(tier) or "").rsplit("_", 1)[-1]
    if multiplier.endswith("x") and multiplier[:-1].isdigit():
        return f"{label} {multiplier}"
    return label


def read_credentials(path: Path | None = None) -> Credentials:
    """Read the current login without changing it."""
    try:
        data = json.loads((path or credentials_path()).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AuthRequiredError(
            "Claude Code 로그인 정보를 찾을 수 없습니다. 터미널에서 claude auth login으로 로그인해 주세요."
        ) from None
    except (OSError, ValueError, RecursionError):
        # Claude Code may be replacing the file, so this is worth retrying.
        # The cause is dropped because a decode error carries the file's contents.
        raise UsageError("Claude Code 로그인 정보를 읽지 못했습니다.") from None

    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    token = _text(oauth.get("accessToken")) if isinstance(oauth, dict) else None
    if token is None:
        raise AuthRequiredError("Claude 구독 계정으로 Claude Code에 로그인해 주세요.")

    expires_ms = _number(oauth.get("expiresAt"))
    account, organization = _text(oauth.get("accountUuid")), _text(oauth.get("organizationUuid"))
    return Credentials(
        access_token=token,
        expires_at=expires_ms / 1000 if expires_ms is not None else None,
        plan=_plan_label(oauth.get("subscriptionType"), oauth.get("rateLimitTier")),
        account_key=(account, organization) if account and organization else None,
    )


def _reset_timestamp(value: object) -> int | None:
    text = _text(value)
    if text is None:
        return None
    try:
        # Python 3.10 does not accept the "Z" suffix.
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _window(value: object) -> LimitWindow | None:
    if not isinstance(value, dict):
        return None
    used = _number(value.get("utilization"))
    if used is None:
        return None
    # Round up like Claude Code, without letting float noise such as 28.000000001 add a percent.
    percent = math.ceil(round(max(0.0, min(100.0, used)), 6))
    return LimitWindow(percent, _reset_timestamp(value.get("resets_at")))


def parse_usage(payload: object, *, plan: str, fetched_at: int) -> UsageSnapshot:
    if not isinstance(payload, dict):
        raise UsageError("Claude 사용량 응답 형식이 올바르지 않습니다.")
    five_hour, seven_day = _window(payload.get("five_hour")), _window(payload.get("seven_day"))
    if five_hour is None and seven_day is None:
        raise UsageError("Claude 응답에 사용량 한도 정보가 없습니다.")
    return UsageSnapshot(plan, five_hour, seven_day, fetched_at)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward the Authorization header to another address."""

    def redirect_request(self, *_args, **_kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _retry_after_seconds(value: str | None, now: float) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - now
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _request_usage(token: str, timeout: float) -> Any:
    request = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "anthropic-beta": OAUTH_BETA,
            "User-Agent": "claude-usage-mini-widget",
        },
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = response.read(_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code in (401, 403):
                raise AuthRequiredError(
                    "Claude 로그인이 거부되었습니다. Claude Code를 실행해 로그인 상태를 확인해 주세요."
                ) from None
            if exc.code == 429:
                raise RateLimitedError(
                    "Claude 사용량 조회 요청이 제한되었습니다. 잠시 후 자동으로 다시 조회합니다.",
                    _retry_after_seconds(exc.headers.get("Retry-After"), time.time()),
                ) from None
            raise UsageError(f"Claude 사용량 서버가 오류를 반환했습니다. (HTTP {exc.code})") from None
    except (OSError, http.client.HTTPException) as exc:
        raise UsageError("Claude 사용량 서버에 연결하지 못했습니다.") from exc
    if len(body) > _MAX_RESPONSE_BYTES:
        raise UsageError("Claude 사용량 응답이 너무 큽니다.")
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise UsageError("Claude 사용량 응답을 해석하지 못했습니다.") from None


class ClaudeUsageClient:
    """Keep API requests rare even though the widget asks for usage every minute."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshot: UsageSnapshot | None = None
        self._account_key: tuple[str, str] | None = None
        self._wait_until = 0.0
        self._rate_limit_strikes = 0
        self._rejected_token: str | None = None
        self._rejected_until = 0.0

    def query(self, timeout: float = 15.0, *, force: bool = False) -> UsageSnapshot:
        with self._lock:
            credentials = read_credentials()
            if credentials.account_key != self._account_key:
                # Another account's numbers must never be shown as this one's.
                self._account_key = credentials.account_key
                self._snapshot = None

            now = time.time()
            snapshot = self._snapshot
            if snapshot is not None and self._is_fresh(snapshot, now, force=force):
                return snapshot
            if now < self._wait_until:
                if snapshot is not None:
                    return snapshot
                raise RateLimitedError(
                    "Claude 사용량 조회 요청이 제한되었습니다. 잠시 후 자동으로 다시 조회합니다."
                )
            if credentials.expires_at is not None and credentials.expires_at <= now:
                raise AuthRequiredError(
                    "Claude 로그인 토큰이 만료되었습니다. Claude Code를 한 번 실행하면 자동으로 갱신됩니다."
                )
            if credentials.access_token == self._rejected_token and now < self._rejected_until:
                raise AuthRequiredError(
                    "Claude 로그인이 거부되었습니다. Claude Code를 실행해 로그인 상태를 확인해 주세요."
                )
            return self._fetch(credentials, timeout, now)

    @staticmethod
    def _is_fresh(snapshot: UsageSnapshot, now: float, *, force: bool) -> bool:
        age = now - snapshot.fetched_at
        if age < 0:
            return False  # The system clock moved backwards.
        if force:
            return age < MANUAL_REFRESH_SECONDS
        window_reset = any(
            window is not None
            and window.resets_at is not None
            and snapshot.fetched_at < window.resets_at <= now
            for window in (snapshot.five_hour, snapshot.seven_day)
        )
        return age < CACHE_TTL_SECONDS and not window_reset

    def _fetch(self, credentials: Credentials, timeout: float, now: float) -> UsageSnapshot:
        try:
            payload = _request_usage(credentials.access_token, timeout)
        except RateLimitedError as exc:
            wait = RATE_LIMIT_WAITS[min(self._rate_limit_strikes, len(RATE_LIMIT_WAITS) - 1)]
            self._rate_limit_strikes += 1
            self._wait_until = now + min(RATE_LIMIT_WAITS[-1], max(wait, exc.retry_after or 0))
            if self._snapshot is not None:
                return self._snapshot
            raise
        except AuthRequiredError:
            self._rejected_token = credentials.access_token
            self._rejected_until = now + REJECTED_TOKEN_WAIT_SECONDS
            raise
        self._rate_limit_strikes = 0
        self._rejected_token = None
        self._snapshot = parse_usage(payload, plan=credentials.plan, fetched_at=int(now))
        return self._snapshot


_CLIENT = ClaudeUsageClient()


def query_usage(timeout: float = 15.0, *, force: bool = False) -> UsageSnapshot:
    return _CLIENT.query(timeout, force=force)
