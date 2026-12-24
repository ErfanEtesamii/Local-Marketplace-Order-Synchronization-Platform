"""
Outage alerts for marketplace sources (2026-10).

WHY THIS EXISTS: on 2026-10-11 ~17:05 (Iran time) Digikala started
answering every request with 401 "Invalid User-Agent!". All three Digikala
pollers failed every cycle for ~17 hours and nobody knew, because a failed
fetch was only logged. Orders were not lost (the watermark never advanced)
but they reached Didar/Telegram many hours late.

DESIGN:
  - SourceStatusTracker: SyncEngine records, per source, every fetch
    success / failure. A source is "failing" from its first failure until
    its next success; the timestamp of that first failure and the last
    error message are kept. Works for every source, including the Digikala
    FBD warehouse source (whose get_last_sync_time is a data floor, not a
    heartbeat, so check_health() can't be used for it).
  - SourceOutageAlerter: called once per poll cycle. When a source has
    been failing continuously for >= STALE_ALERT_MINUTES it sends ONE
    Telegram alert (with the last error), then a reminder every
    SOURCE_ALERT_REMINDER_MINUTES while it is still down, and a
    "recovered" message when it comes back. A message is only counted as
    sent if the send succeeded, so a Telegram outage is retried next
    cycle instead of silently swallowing the alert.

State is in-memory only: after a restart the clock starts again from the
first failure. Best-effort by design - never raises into the poll cycle.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

import httpx

from src.logger import get_logger

log = get_logger(__name__)

DEFAULT_ALERT_AFTER_MINUTES = 30
DEFAULT_REMINDER_MINUTES = 12 * 60
_MAX_ERROR_CHARS = 300


# Persian display names for the alert text (unknown source -> raw name).
SOURCE_LABELS = {
    "snappshop": "اسنپ‌شاپ (حساب ۱)",
    "snappshop2": "اسنپ‌شاپ (حساب ۲)",
    "digikala": "دیجی‌کالا",
    "digikala2": "دیجی‌کالا سریع",
    "digikala_warehouse": "انبار دیجی‌کالا (FBD)",
    "basalam": "باسلام",
    "tapsishop": "تپسی‌شاپ",
    "farazhonar": "فراز هنر",
}

# Failure categories, lowest priority first. While a source is down the
# error can alternate (e.g. DNS blips between real 401s); the alert shows
# the most actionable reason seen during the outage, not just the latest.
_PRIORITY = {"network": 0, "timeout": 1, "unknown": 2, "server": 3, "rate": 4,
             "notfound": 5, "auth": 6}

_REASONS = {
    "auth": (
        "توکن یا کلید دسترسی نامعتبر یا منقضی شده است",
        "توکن جدید را در فایل .env وارد و سرویس را ری‌استارت کنید",
    ),
    "notfound": (
        "آدرس یا شناسه فروشنده اشتباه است",
        "مقدار آدرس و شناسه فروشنده در .env را بررسی کنید",
    ),
    "rate": (
        "تعداد درخواست‌ها بیش از حد مجاز است",
        "معمولاً خودش برطرف می‌شود؛ اگر ادامه داشت فاصله پولینگ را بیشتر کنید",
    ),
    "server": (
        "سرور سرویس‌دهنده خطا می‌دهد",
        "مشکل از سمت خود آن پلتفرم است؛ معمولاً خودش درست می‌شود",
    ),
    "network": (
        "اینترنت یا DNS سرور قطع است",
        "اتصال اینترنت و DNS سرور را بررسی کنید",
    ),
    "timeout": (
        "پلتفرم به‌موقع پاسخ نمی‌دهد",
        "معمولاً موقتی است؛ اگر ادامه داشت اتصال سرور را بررسی کنید",
    ),
}


def classify_error(exc: BaseException) -> tuple[str, str, str | None]:
    """Map an exception to (category, reason_fa, hint_fa). Unknown errors
    return a short raw message as the reason and no hint."""
    cur: BaseException | None = exc
    for _ in range(5):  # walk __cause__/__context__ a few levels
        if cur is None:
            break
        if isinstance(cur, httpx.HTTPStatusError):
            code = cur.response.status_code
            if code in (401, 403):
                cat = "auth"
            elif code == 404:
                cat = "notfound"
            elif code == 429:
                cat = "rate"
            elif code >= 500:
                cat = "server"
            else:
                break
            reason, hint = _REASONS[cat]
            return cat, f"{reason} (کد {code})", hint
        if isinstance(cur, httpx.TimeoutException):
            return ("timeout", *_REASONS["timeout"])
        if isinstance(cur, httpx.TransportError):
            reason, hint = _REASONS["network"]
            return "network", reason, hint
        cur = cur.__cause__ or cur.__context__
    raw = f"{type(exc).__name__}: {exc}"
    if len(raw) > _MAX_ERROR_CHARS:
        raw = raw[:_MAX_ERROR_CHARS] + "..."
    return "unknown", f"خطای ناشناخته ({raw})", None


def _env_minutes(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass
class SourceState:
    first_failure_at: datetime | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    category: str | None = None
    reason: str | None = None
    hint: str | None = None
    down_since: datetime | None = None  # kept after recovery for the notice
    # alerter bookkeeping
    alerted: bool = False
    last_alert_at: datetime | None = None


class SourceStatusTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, SourceState] = {}

    def record_success(self, source: str) -> None:
        with self._lock:
            state = self._states.setdefault(source, SourceState())
            if state.first_failure_at is not None:
                state.down_since = state.first_failure_at
            state.first_failure_at = None
            state.last_error = None
            state.consecutive_failures = 0
            state.category = state.reason = state.hint = None

    def record_failure(
        self, source: str, exc: BaseException, now: datetime | None = None
    ) -> None:
        now = now or datetime.now(timezone.utc)
        message = f"{type(exc).__name__}: {exc}"
        if len(message) > _MAX_ERROR_CHARS:
            message = message[:_MAX_ERROR_CHARS] + "..."
        with self._lock:
            state = self._states.setdefault(source, SourceState())
            if state.first_failure_at is None:
                state.first_failure_at = now
            state.consecutive_failures += 1
            state.last_error = message
            category, reason, hint = classify_error(exc)
            if (
                state.category is None
                or _PRIORITY.get(category, 2) >= _PRIORITY.get(state.category, 2)
            ):
                state.category, state.reason, state.hint = category, reason, hint

    def snapshot(self) -> dict[str, SourceState]:
        with self._lock:
            return dict(self._states)

    def state(self, source: str) -> SourceState:
        with self._lock:
            return self._states.setdefault(source, SourceState())


def _fmt_duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} ساعت و {mins} دقیقه"
    if hours:
        return f"{hours} ساعت"
    return f"{mins} دقیقه"


class SourceOutageAlerter:
    def __init__(
        self,
        tracker: SourceStatusTracker,
        send: Callable[[str], bool],
        alert_after: timedelta | None = None,
        reminder_every: timedelta | None = None,
    ) -> None:
        self._tracker = tracker
        self._send = send
        self._alert_after = alert_after or timedelta(
            minutes=_env_minutes("STALE_ALERT_MINUTES", DEFAULT_ALERT_AFTER_MINUTES)
        )
        self._reminder_every = reminder_every or timedelta(
            minutes=_env_minutes("SOURCE_ALERT_REMINDER_MINUTES", DEFAULT_REMINDER_MINUTES)
        )

    def check(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        try:
            for source, state in self._tracker.snapshot().items():
                self._check_one(source, state, now)
        except Exception:  # never break the poll cycle
            log.exception("source_alerts: check failed")

    @staticmethod
    def _label(source: str) -> str:
        return SOURCE_LABELS.get(source, source)

    @staticmethod
    def _problem_lines(state: SourceState) -> str:
        lines = [f"❌ مشکل: {state.reason or state.last_error}"]
        if state.hint:
            lines.append(f"🔧 راه‌حل: {state.hint}")
        return "\n".join(lines)

    def _check_one(self, source: str, state: SourceState, now: datetime) -> None:
        label = self._label(source)
        failing = state.first_failure_at is not None
        if failing:
            down_for = now - state.first_failure_at
            if down_for < self._alert_after:
                return
            if not state.alerted:
                text = (
                    f"🚨 دریافت سفارش قطع شده\n"
                    f"📦 منبع: {label}\n"
                    f"⏱ مدت: {_fmt_duration(down_for)}\n"
                    f"{self._problem_lines(state)}\n\n"
                    "سفارش‌های جدید تا رفع مشکل وارد دیدار و تلگرام نمی‌شوند."
                )
                if self._send(text):
                    state.alerted = True
                    state.last_alert_at = now
                    log.warning("source_alerts: outage alert sent for %s", source)
            elif state.last_alert_at is None or now - state.last_alert_at >= self._reminder_every:
                text = (
                    f"⏰ هنوز قطع است\n"
                    f"📦 منبع: {label}\n"
                    f"⏱ مدت: {_fmt_duration(down_for)}\n"
                    f"{self._problem_lines(state)}"
                )
                if self._send(text):
                    state.last_alert_at = now
        elif state.alerted:
            text = f"✅ {label} سالم است و دریافت سفارش‌ها دوباره کار می‌کند."
            if state.down_since is not None:
                text += f"\n⏱ مدت قطعی: {_fmt_duration(now - state.down_since)}"
            if self._send(text):
                state.alerted = False
                state.last_alert_at = None
                state.down_since = None
                log.info("source_alerts: recovery notice sent for %s", source)
