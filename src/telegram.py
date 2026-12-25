"""
Telegram notifications for the order sync platform.

Single entry point for all Telegram-side work: a per-order alert right
after a deal is created in Didar, end-of-day / end-of-week /
end-of-month / end-of-year aggregate reports, and an interactive
/report command that lets the operator pick any custom Jalali date
range via inline-keyboard buttons and get the same kind of report for
it - all in Persian (Jalali calendar, RTL).

DESIGN CHOICES:

- Pure no-op when TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is unset. The
  SyncEngine calls into this module after every successful Didar sync,
  and main.py's poll cycle calls into it every cycle for the report
  rollover check - a Telegram outage or missing config must never
  affect order syncing. Every public method wraps its real work in
  try/except and only logs failures, mirroring the SyncEngine's own
  "each source isolated" pattern.

- The bot is instantiated lazily inside is_configured() rather than in
  __init__, because importing the SyncEngine shouldn't need a working
  Telegram connection (and should never make a network call at import
  time - tests import SyncEngine without env vars set).

- Fan-out to multiple recipients: TELEGRAM_CHAT_ID (legacy, single) and
  TELEGRAM_CHAT_ID_1..TELEGRAM_CHAT_ID_10 are all merged into one list -
  every per-order notification and every report is sent to every
  configured chat id independently. Each accepts either a numeric chat
  id or a "@channel_username" string, per the feature request - only a
  value that's neither numeric nor "@..." is skipped (logged) rather
  than disabling the whole feature, and a send failure to one recipient
  never blocks sends to the others (see _send()).

- All reports - the daily/weekly/monthly/yearly ones AND the
  custom-range /report picker - are built LIVE from Didar itself
  (POST /deal/search_v2), not from this project's own local sync
  cache (Repository.get_amount_stats_since()/synced_orders). Changed
  2026-09 (client request: "باید ... با اندپوینت مستقیم از خود دیدار
  بگیره نه اینکه سفارش هایی که روی سیستم ثبت شدن رو بررسی کنه") after
  the local cache was found to silently undercount whenever a poll
  cycle was missed for longer than the sync engine's own fetch window
  - Didar is the account's actual source of truth and never has that
  gap. One consequence: every report now shows count + total sale
  amount only, no products/shipping breakdown - see
  DidarDealClient.get_won_stats()'s docstring for why that split
  isn't retrievable from Didar at all once a deal is saved.
  (Repository.get_amount_stats_since() and _format_report_message
  still exist, unused by any report now, purely so historical local
  figures remain queryable if ever needed.)

  EVERY aggregate report - daily/weekly/monthly/yearly and the
  custom-range /report picker - now goes through ONE path:
  _build_channel_report() -> DidarDealClient.get_channel_report() ->
  src/didar/deal_channel_report.py (2026-09, client request). It is
  Deal-level (each Didar Deal once, priced from Deal.Price, counted only
  if its own RegisterTime is in the window - never by Status, which made
  Didar's SearchFromTime/SearchToTime match when a deal was TOUCHED, not
  created), broken down by marketplace Channel (the Deal's LabelIds)
  instead of Pending/Won/Lost, with Total always == sum of Channels +
  "سایر". Read that module's docstring for the rules. The earlier
  per-label/per-source implementations (_aggregate_live,
  _aggregate_live_breakdown and their formatters) were removed so no
  period can carry its own copy of the logic. get_won_stats() is kept
  only for its docstring's explanation of the missing products/shipping
  split above and is otherwise unused now.

- Report scheduling is a per-poll-cycle rollover check
  (check_and_send_reports(), called from main.py's _poll_cycle), not a
  cron trigger. Two reasons: (1) APScheduler's cron trigger only
  understands the Gregorian calendar, so a Gregorian "day=1" cron
  job drifts against Jalali month boundaries (a Jalali month is 29-31
  days and doesn't line up with Gregorian day-of-month); (2) rollover
  detection also works out-of-the-box in the local server's clock
  without a separate timezone= argument to get wrong. Each check is a
  handful of dict lookups plus a Jalali date computation, so running it
  every poll cycle (default: every 2 minutes) is cheap. Markers are
  persisted (Repository.get/set_report_marker), so a restart never
  re-sends or silently skips a report even though the trigger isn't a
  dedicated once-a-day job. The same rollover-check approach is used
  for the yearly report: a Jalali year doesn't start on Gregorian
  Jan 1 either, so a Gregorian cron would drift there too.

- PLAIN SYNCHRONOUS HTTP, NO asyncio (2026-09 rewrite - root cause of
  the "orders sync to Didar but Telegram never fires" incident): this
  used to go through python-telegram-bot's async `Bot`, run via a
  single "persistent" event loop this notifier kept open for its whole
  lifetime (see git history for `_get_loop()`/`_run()`). That was
  itself a fix for an earlier bug (a fresh `asyncio.run()` per call
  closing its loop while PTB's pooled httpx connection stayed bound to
  it), but it didn't actually solve things: main.py's scheduler
  (`BlockingScheduler`) runs every poll-cycle job through APScheduler's
  default `ThreadPoolExecutor`, so different poll cycles can - and in
  production did - execute on different OS threads while the *first*
  manual `_poll_cycle()` call in `run_forever()` happens on the main
  thread. Reusing one asyncio loop/httpx connection pool across
  threads like that is exactly what kept producing intermittent
  `RuntimeError('Event loop is closed')` (confirmed in production logs
  throughout 2026-09-01, well after the "persistent loop" fix had
  already been deployed - e.g. "failed to send per-order notification
  for digikala order 361691017" right after that same order's Didar
  deal was created successfully). Since `notify_new_order()`/
  `notify_new_deal()` catch and only log every error (by design - a
  Telegram outage must never break order syncing) and
  `Repository.mark_synced()`/`mark_deal_notified()` already ran before
  the send, a failure at that point used to mean the message was gone
  forever - nothing ever retried it.

  The fix has two parts:
    1. Talk to the Telegram Bot API directly over plain synchronous
       HTTP (`httpx.Client`, not `httpx.AsyncClient`) - see
       `_post_message()`. No event loop, no thread affinity, nothing
       to go stale across a thread-pool hand-off.
    2. A failed send is no longer just logged and dropped: `_deliver()`
       persists it to `Repository`'s `notification_failures` table,
       and `retry_pending_notifications()` (called every poll cycle
       from main.py, same pattern as `SyncEngine.
       retry_pending_failures()`) retries it on a later cycle instead
       of it being silently lost - this is the piece that was missing
       even when the send itself worked reliably: a real transient
       Telegram/network hiccup had no retry path of its own.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Optional, Union

import httpx
import jdatetime

from src import bale_outbox
from src.config import settings
from src.db.repository import Repository
from src.didar.deal_channel_report import DealChannelReport, DealReportError, format_channel_report
from src.didar.deal_client import DidarDealClient
from src.http_utils import default_retry, raise_for_status_with_body
from src.logger import get_logger
from src.shipping_fees import shipping_fee_rial

if TYPE_CHECKING:
    # Only for type hints - see notify_new_deal() below. No runtime
    # import: src/didar/deal_poller.py has no dependency on this module
    # and shouldn't gain one just because this file references its type.
    from src.didar.deal_poller import NewDealInfo

log = get_logger(__name__)

_TELEGRAM_API_BASE = "https://api.telegram.org"


class TelegramError(Exception):
    """Raised for a Telegram Bot API error response (`ok: false`) or a
    network/transport failure while talking to it. Our own lightweight
    stand-in for python-telegram-bot's exception of the same name, kept
    so the switch to a plain synchronous HTTP client (see module
    docstring) didn't have to touch every `except TelegramError` clause
    below."""

# Iran has not observed daylight saving time since 2022, so a fixed
# UTC+03:30 offset is correct year-round and avoids depending on the
# `tzdata` package (needed for zoneinfo lookups on Windows, where this
# service is deployed - see README/deploy/).
IRAN_TZ = timezone(timedelta(hours=3, minutes=30))

# Persian digit set - jdatetime's strftime uses Latin digits by default
# and dates should look native in the chat (per the feature request's
# own example: "۱۴۰۵/۰۶/۰۹ — ۱۸:۴۲").
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

# Money is intentionally left in ASCII digits with a plain comma
# (e.g. "12,500,000") - that's the exact example given for monetary
# values, distinct from the Persian-digit convention used for dates.
_KEYCAP_DIGITS = {
    "0": "0\ufe0f\u20e3", "1": "1\ufe0f\u20e3", "2": "2\ufe0f\u20e3",
    "3": "3\ufe0f\u20e3", "4": "4\ufe0f\u20e3", "5": "5\ufe0f\u20e3",
    "6": "6\ufe0f\u20e3", "7": "7\ufe0f\u20e3", "8": "8\ufe0f\u20e3",
    "9": "9\ufe0f\u20e3",
}

_WEEKDAY_FA = ["شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "پنج‌شنبه", "جمعه"]

_MONTH_NAMES_FA = [
    "", "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
]

# Platform emoji mapping (distinct color circle per platform). Since
# 2026-11 these are the SAME colors the aggregate reports use for each
# Channel (CHANNEL_EMOJI in src/didar/deal_channel_report.py): دیجی‌کالا
# 🔴, اسنپ 🟣, تپسی 🟠, سایت فرازهنر 🟢, باسلام 🔵 - so an order's message
# and its line in a report share one color (client request). If a color
# changes there, change it here too. An unknown source still falls back
# to a neutral "⚪" (see _format_new_order_message).
_PLATFORM_DISPLAY = {
    "digikala": ("🔴", "دیجی‌کالا"),
    # Second Digikala store (src/marketplaces/digikala2.py) - same
    # purple circle (same underlying platform), distinct display name
    # so per-order Telegram messages/reports are still distinguishable
    # between the two stores.
    "digikala2": ("🔴", "دیجی‌کالا (فروشگاه دوم)"),
    "basalam": ("🔵", "باسلام"),
    "tapsishop": ("🟠", "تپسی‌شاپ"),
    "farazhonar": ("🟢", "فرازهنر"),
    "snappshop": ("🟣", "اسنپ‌شاپ"),
    # Second SnappShop vendor account (src/marketplaces/snappshop2.py) -
    # same purple circle (same underlying platform), distinct display
    # name so per-order Telegram messages/reports are still
    # distinguishable between the two accounts - same reasoning as
    # "digikala2" above.
    "snappshop2": ("🟣", "اسنپ‌شاپ (فروشگاه دوم)"),
}

# Reverse lookup (Didar Deal Label title -> emoji) so the manual-deal
# message (_format_new_deal_message) can show the same emoji as the
# automatic order message when NewDealInfo.platform_label matches one
# of this account's known marketplace Label titles. A label title that
# doesn't match any of these (or no label at all) falls back to "⚪"
# with the raw label text (or "نامشخص") - never raises.
_PLATFORM_EMOJI_BY_TITLE = {title: emoji for emoji, title in _PLATFORM_DISPLAY.values()}

# Width (in "═" characters) of the report box, matched to the box shown
# in the feature request's daily-report example. Centering text inside it
# is best-effort only - Telegram renders with a proportional font and
# emoji glyphs don't have a fixed character width, so perfect visual
# centering isn't achievable regardless of how the padding is computed.
_BOX_WIDTH = 26

# ------------------------------------------------------------------
# Custom-range report picker (interactive /report command)
# ------------------------------------------------------------------
# Client request, 2026-09: a report "like the yearly one" but for any
# Jalali date range picked on demand - confirmed with the client that
# they choose the exact range themselves each time (e.g. "3 Tir to 6
# Azar"), not a fixed recurring schedule, so this is driven entirely by
# inline-keyboard button presses in Telegram rather than a cron job.
#
# Deliberately STATELESS: every button's callback_data encodes the
# partial date being built (e.g. "rpt:sm:1405:04" = start date, year
# 1405 already chosen, now picking the month) instead of keeping picker
# progress in a server-side session keyed by chat id. A process restart
# mid-pick just makes the next press on that stale keyboard fail
# harmlessly (nothing keys off in-memory state that could vanish) - the
# user re-sends /report. No per-chat session table or expiry logic
# needed. Telegram caps callback_data at 64 bytes; the longest value
# used here ("rpt:ed:1405-04-03:1405-09-06") is well under that.
_REPORT_CALLBACK_PREFIX = "rpt:"

# Label of the persistent bottom-of-chat button (see
# _report_reply_keyboard() below). Checked verbatim against incoming
# message text in _handle_report_message(), same as the "/report"
# command text - so this string must stay in sync between the keyboard
# builder and the handler.
_REPORT_MENU_BUTTON_TEXT = "📊 دریافت گزارش بازه دلخواه"

# Three fixed "quick report" buttons on the persistent bottom menu (client
# request 2026-11): one tap, no date picker. Same mechanism as
# _REPORT_MENU_BUTTON_TEXT above - the label comes back as plain message
# text, so these strings must stay in sync between _report_reply_keyboard()
# and _handle_report_message().
#
# ROLLING windows ending "now" (24h = exactly 24 hours back, 7d = 7*24h,
# 30d = 30*24h), NOT calendar days - the buttons say "گذشته" (past), and a
# rolling window is what that literally means at any time of day. Calendar
# periods are what the automatic daily/weekly/monthly reports and the
# custom-range picker are for. They go through the same single report path
# (_build_channel_report -> Didar, Deal-level, per-Channel) as every other
# aggregate report, so Total == sum of Channels holds here too.
#
# Labels are SHORT on purpose (2026-11): the first version ("دریافت گزارش
# ۲۴ ساعت گذشته") wrapped onto two lines in a 2-column grid on phones and
# looked cramped. The first-version labels are still ACCEPTED (see
# _LEGACY_* below) because Telegram keeps showing a user's old keyboard
# until they press /start again - an old button must keep working.
# The first button is TODAY's report (client request 2026-12-08): from Iran-local
# midnight until now, not a rolling 24 hours. Its constant keeps the old name.
_REPORT_LAST_24H_BUTTON_TEXT = "🕐 گزارش امروز"
_TODAY_WINDOW = "today"
_REPORT_LAST_7D_BUTTON_TEXT = "📅 گزارش ۷ روز"
_REPORT_LAST_30D_BUTTON_TEXT = "🗓 گزارش ۳۰ روز"
_REPORT_CUSTOM_BUTTON_TEXT = "📊 گزارش دلخواه"
_LEGACY_LAST_24H_BUTTON_TEXT = "🕐 دریافت گزارش ۲۴ ساعت گذشته"
_LEGACY_24H_SHORT_BUTTON_TEXT = "🕐 گزارش ۲۴ ساعت"
_LEGACY_LAST_7D_BUTTON_TEXT = "📅 دریافت گزارش ۷ روز گذشته"
_LEGACY_LAST_30D_BUTTON_TEXT = "🗓 دریافت گزارش ۳۰ روز گذشته"

# button text (current AND legacy) -> (report title, window length,
# human label of the window used in the "from X ago until now" line)
_ROLLING_REPORTS = {}
for _texts, _title, _window, _label in (
    ((_REPORT_LAST_24H_BUTTON_TEXT, _LEGACY_LAST_24H_BUTTON_TEXT, _LEGACY_24H_SHORT_BUTTON_TEXT),
     "📊 گزارش امروز", _TODAY_WINDOW, ""),
    ((_REPORT_LAST_7D_BUTTON_TEXT, _LEGACY_LAST_7D_BUTTON_TEXT),
     "📊 گزارش ۷ روز گذشته", timedelta(days=7), "۷ روز"),
    ((_REPORT_LAST_30D_BUTTON_TEXT, _LEGACY_LAST_30D_BUTTON_TEXT),
     "📊 گزارش ۳۰ روز گذشته", timedelta(days=30), "۳۰ روز"),
):
    for _text in _texts:
        _ROLLING_REPORTS[_text] = (_title, _window, _label)

# Every text that starts the custom-range picker from the bottom menu:
# the short current label and the original long one (same button, old
# keyboards).
_CUSTOM_REPORT_BUTTON_TEXTS = (_REPORT_CUSTOM_BUTTON_TEXT, _REPORT_MENU_BUTTON_TEXT)

# Appended to every ON-DEMAND report (the three quick buttons and the
# custom-range picker) so whoever pulls a report knows they don't need to
# pull today's by hand. True because check_and_send_reports() sends the
# daily report on the first poll cycle after Iran-local midnight (see
# _check_daily_rollover). Worded "every night" rather than "tonight" so it
# is still correct when someone pulls a report at 00:30.
_AUTO_DAILY_REPORT_NOTE = "🕛 گزارش روزانه هر شب ساعت ۱۲ به‌صورت خودکار ارسال می‌شود."

# Key under which the getUpdates offset is persisted, via Repository's
# report_progress table (see get/set_report_marker) - reused as the
# generic key-value store it already is rather than adding a dedicated
# table just for one integer.
_UPDATE_OFFSET_MARKER = "telegram_update_offset"

# Offer the current Jalali year and the one before it as start/end year
# choices - this business only started keeping data in 1405, but one
# extra year of headroom costs nothing and avoids hardcoding a single
# year.
_REPORT_YEAR_SPAN = 2


def _to_persian_digits(text: str) -> str:
    """Convert ASCII digits in `text` to Persian (۰-۹)."""
    return text.translate(_PERSIAN_DIGITS)


def _format_rial(amount) -> str:
    """Format a Decimal/int/float Rial amount with thousands separators,
    e.g. 12500000 -> "12,500,000". None is treated as 0."""
    if amount is None:
        amount = 0
    rial = int(round(float(amount)))
    return f"{rial:,}"


def _emoji_number(n: int) -> str:
    """Render `n` as keycap-digit emoji (1️⃣, 2️⃣, ... 🔟 for exactly 10,
    then keycap digits concatenated for 11+, e.g. 11 -> "1️⃣1️⃣")."""
    if n == 10:
        return "🔟"
    return "".join(_KEYCAP_DIGITS[d] for d in str(n))


def _iranian_weekday(d: "jdatetime.date") -> int:
    """0=Saturday .. 6=Friday, for the Iranian week. Deliberately computed
    from Python's own `date.weekday()` (Monday=0..Sunday=6) via
    `d.togregorian()`, rather than trusting jdatetime.date.weekday()'s own
    convention - saves depending on a library detail we can't verify
    against a real interpreter with jdatetime installed in this
    environment. Mapping: Saturday(5)->0, Sunday(6)->1, Monday(0)->2,
    Tuesday(1)->3, Wednesday(2)->4, Thursday(3)->5, Friday(4)->6."""
    return (d.togregorian().weekday() - 5) % 7


def _jalali_key(d: "jdatetime.date") -> str:
    """Stable string key for a Jalali date, used as a rollover marker."""
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


def _jalali_from_key(key: str) -> "jdatetime.date":
    year, month, day = (int(part) for part in key.split("-"))
    return jdatetime.date(year, month, day)


def _jalali_date_str(d: "jdatetime.date") -> str:
    return _to_persian_digits(f"{d.year:04d}/{d.month:02d}/{d.day:02d}")


def _jalali_days_in_month(year: int, month: int) -> int:
    """Days in a Jalali month: 31 for months 1-6, 30 for months 7-11,
    and for month 12 (Esfand) 29 normally or 30 in a leap year. Rather
    than reimplementing the Jalali leap-year rule (33-year cycle) by
    hand, this probes jdatetime.date itself - it already raises
    ValueError for an invalid day, exactly like the stdlib datetime.date
    it mirrors (same "don't trust an unverified library detail, check
    what's actually installed" caution as _iranian_weekday() above)."""
    if month <= 6:
        return 31
    if month <= 11:
        return 30
    try:
        jdatetime.date(year, 12, 30)
        return 30
    except ValueError:
        return 29


def _current_jalali_year() -> int:
    now_local = datetime.now(timezone.utc).astimezone(IRAN_TZ)
    return jdatetime.date.fromgregorian(date=now_local.date()).year


def _inline_keyboard(rows: list) -> dict:
    """Build a Telegram `reply_markup` dict from rows of (label,
    callback_data) tuples."""
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row]
            for row in rows
        ]
    }


def _report_cancel_row() -> list:
    return [("❌ لغو", f"{_REPORT_CALLBACK_PREFIX}cancel")]


def _report_start_keyboard() -> dict:
    """Single-button keyboard that kicks off the /report picker from a
    button press (callback_data "rpt:begin") instead of the operator
    having to type the /report command by hand. Reused on /start and on
    every "picker ended" message (cancelled, error, or a finished
    report) so there's always a friendly way back in - see
    _handle_report_callback's "begin" action."""
    return _inline_keyboard([[(_REPORT_MENU_BUTTON_TEXT, f"{_REPORT_CALLBACK_PREFIX}begin")]])


def _report_reply_keyboard(extra_rows: Optional[list] = None) -> dict:
    """Persistent bottom-of-chat menu (Telegram ReplyKeyboardMarkup): a
    2x2 grid - 24h / 7d on the first row, 30d / custom range on the second
    (2026-11; before that it was the single custom-range button, the same
    one _report_start_keyboard() offers inline), pinned above
    the message box on every screen instead of attached to one message -
    client request 2026-09: wants this bot's home screen to look like
    the button-grid on the Price Manager bot instead of relying on
    typing /report or finding the inline button in an old message.
    Sent once (on /start); Telegram keeps a ReplyKeyboardMarkup visible
    for every later message in the chat until it's explicitly replaced
    or removed, so nothing needs to re-send it on each reply."""
    return {
        "keyboard": [
            # Each row is listed left-to-right as Telegram draws it, so a
            # Persian reader (right-to-left) sees 24h then 7d on the first
            # row and 30d then custom on the second.
            [
                {"text": _REPORT_LAST_7D_BUTTON_TEXT},
                {"text": _REPORT_LAST_24H_BUTTON_TEXT},
            ],
            [
                {"text": _REPORT_CUSTOM_BUTTON_TEXT},
                {"text": _REPORT_LAST_30D_BUTTON_TEXT},
            ],
            *(extra_rows or []),
        ],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "یکی از گزارش‌ها را انتخاب کنید 👇",
    }


def _report_year_keyboard(next_prefix: str) -> dict:
    """`next_prefix` is e.g. "rpt:sy" or "rpt:ey:1405-04-03" - the year
    picked gets appended as ":<year>"."""
    current = _current_jalali_year()
    years = [current - offset for offset in range(_REPORT_YEAR_SPAN - 1, -1, -1)]
    row = [(_to_persian_digits(str(y)), f"{next_prefix}:{y}") for y in years]
    return _inline_keyboard([row, _report_cancel_row()])


def _report_month_keyboard(next_prefix: str) -> dict:
    """`next_prefix` is e.g. "rpt:sm:1405" - the month picked gets
    appended as ":<month>". 3 months per row, in calendar order."""
    rows = []
    for start in range(1, 13, 3):
        rows.append([
            (_MONTH_NAMES_FA[m], f"{next_prefix}:{m}")
            for m in range(start, start + 3)
        ])
    rows.append(_report_cancel_row())
    return _inline_keyboard(rows)


def _report_day_keyboard(next_prefix: str, year: int, month: int) -> dict:
    """`next_prefix` is e.g. "rpt:sd:1405:04" - the day picked gets
    appended as ":<day>". 7 buttons per row, matching a calendar week."""
    days = _jalali_days_in_month(year, month)
    rows = []
    for start in range(1, days + 1, 7):
        rows.append([
            (_to_persian_digits(str(d)), f"{next_prefix}:{d}")
            for d in range(start, min(start + 7, days + 1))
        ])
    rows.append(_report_cancel_row())
    return _inline_keyboard(rows)


def _iran_midnight_utc(d: "jdatetime.date") -> datetime:
    """UTC instant corresponding to 00:00 Iran-local time on Jalali date
    `d` - used as the `since`/`until` bounds for report aggregation,
    since synced_at is stored in UTC."""
    gregorian = d.togregorian()
    local_midnight = datetime.combine(gregorian, datetime.min.time(), tzinfo=IRAN_TZ)
    return local_midnight.astimezone(timezone.utc)


def _boxed_title(label: str) -> str:
    """The ╔══╗ / label / ╚══╝ box used by every report, per the feature
    request's daily-report example."""
    pad = max(_BOX_WIDTH - len(label), 0)
    left = pad // 2 + pad % 2
    right = pad // 2
    return (
        "╔" + "═" * _BOX_WIDTH + "╗\n"
        + (" " * left) + label + (" " * right) + "\n"
        + "╚" + "═" * _BOX_WIDTH + "╝"
    )


@dataclass(frozen=True)
class NewStageBreakdown:
    """Count+total for one grouping window of the "مشتری جدید" pipeline-
    stage history (`Repository.new_customer_stage_deals` /
    `get_new_stage_deals()`) - see
    `TelegramNotifier._aggregate_new_stage_breakdown()` below. All zero
    by default, same reasoning as `DealStatusBreakdown` in
    deal_client.py: an empty window contributes nothing when summed."""

    count: int = 0
    total: Decimal = Decimal("0")


# Separates a queued ref_id from the single recipient it is for.
_CHAT_MARK = "|chat:"


class TelegramNotifier:
    """Send Telegram notifications and reports.

    All public methods are best-effort: they log and swallow any error
    so a Telegram problem never propagates into the SyncEngine's success
    path or main.py's poll loop. `is_configured()` is the gate - it
    lazily instantiates the bot client and verifies connectivity via
    get_me() the first time it's called."""

    def __init__(self) -> None:
        self._client: Optional[httpx.Client] = None
        self._chat_ids: list[Union[int, str]] = []
        self._chat_names: dict[str, str] = {}
        self._configured: bool = False
        # Lazily constructed - only the custom-range /report picker
        # needs to talk to Didar directly (see _send_custom_range_report
        # / _get_didar_client below); every other report stays on
        # Repository's local sync cache, so most TelegramNotifier
        # instances (e.g. ones only ever used for per-order
        # notifications) never need this at all.
        self._didar_client: Optional["DidarDealClient"] = None
        # Manual customer-SMS flow (src/sms_batch.py), attached by main.py.
        self.sms_batch = None
        # Set by SyncEngine / main.py so send_alert() can also queue for Bale.
        self.outbox_repository = None

    def close(self) -> None:
        """Release the underlying HTTP connection pool. Optional - the
        process exiting does this anyway - but useful for clean
        shutdown/tests that create many TelegramNotifier instances.
        Plain `httpx.Client.close()` - no event loop to manage anymore,
        see module docstring."""
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
        self._client = None

    # ------------------------------------------------------------------
    # Helper methods (delegates to module-level functions - exposed on
    # the instance because tests exercise them this way)
    # ------------------------------------------------------------------
    def _format_rial(self, amount) -> str:
        return _format_rial(amount)

    def _to_persian_digits(self, text: str) -> str:
        return _to_persian_digits(text)

    # ------------------------------------------------------------------
    # Configuration gate
    # ------------------------------------------------------------------
    def is_configured(self) -> bool:
        """True iff TELEGRAM_BOT_TOKEN is set, at least one recipient chat
        id is set and valid, and the bot can be reached. Caches the result
        so we only call get_me() once per process. Returns False (no
        exception) on any failure.

        Recipients come from TELEGRAM_CHAT_ID (legacy, single) plus
        TELEGRAM_CHAT_ID_1..TELEGRAM_CHAT_ID_10, merged into one
        deduplicated list - every one of them gets every notification and
        report (see _send()). Each may be a numeric chat id or a
        "@channel_username" string; a value that's neither is skipped
        (logged) rather than disabling the whole feature - only having
        zero valid recipients (or no token) disables it."""
        if self._configured:
            return True

        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        raw_ids = self._collect_raw_chat_ids()
        if not token or not raw_ids:
            log.debug("telegram: credentials not set, notifications disabled")
            return False

        chat_ids: list[Union[int, str]] = []
        for raw in raw_ids:
            if raw.startswith("@"):
                chat_ids.append(raw)
            else:
                try:
                    chat_ids.append(int(raw))
                except ValueError:
                    log.warning(
                        "telegram: chat id %r is neither numeric nor a "
                        "@channel_username - skipping this recipient",
                        raw,
                    )
        if not chat_ids:
            log.warning(
                "telegram: no valid chat ids among %r - notifications disabled",
                raw_ids,
            )
            return False

        client = httpx.Client(base_url=f"{_TELEGRAM_API_BASE}/bot{token}", timeout=15.0)
        try:
            # getMe validates the token and is the cheapest call to
            # confirm we can talk to the Telegram API. Catches both
            # network errors and "token revoked" responses. Plain sync
            # HTTP - see module docstring for why this is no longer an
            # async python-telegram-bot call run through an event loop.
            self._request(client, "getMe")
        except TelegramError as exc:
            log.warning("telegram: get_me() failed (%s) - notifications disabled", exc)
            client.close()
            return False
        except Exception:  # pragma: no cover - defensive against httpx errors
            log.exception("telegram: unexpected error during get_me()")
            client.close()
            return False

        self._client = client
        self._chat_ids = chat_ids
        self._chat_names = self._collect_raw_chat_names()
        self._configured = True
        log.info("telegram: bot configured (%d recipient(s): %r)", len(chat_ids), chat_ids)

        # Register /report in Telegram's own command menu (the "/" menu
        # next to the message box) - purely cosmetic, so a failure here
        # must never affect `_configured`; poll_updates() would still
        # answer a hand-typed "/report" either way.
        try:
            self._request(
                client, "setMyCommands",
                commands=[
                    {"command": "start", "description": "شروع کار با بات"},
                    {"command": "report", "description": "گزارش عملکرد یک بازه دلخواه"},
                ],
            )
        except TelegramError as exc:
            log.debug("telegram: setMyCommands failed (non-fatal): %s", exc)

        return True

    def _has_credentials(self) -> bool:
        """True iff TELEGRAM_BOT_TOKEN + at least one chat id are set,
        WITHOUT making any network call (unlike is_configured(), which
        also calls getMe()). Used by notify_new_order()/notify_new_deal()
        to tell apart two very different reasons is_configured() can
        return False:

          1. Telegram genuinely isn't set up (no token/chat id) - this
             is a deliberate no-op, queuing would just accumulate rows
             that can never succeed until someone configures .env.
          2. Credentials ARE present but the getMe() reachability check
             itself failed (e.g. a transient network timeout - see the
             2026-09 production incident where a tapsishop order's
             deal was created fine in Didar but its Telegram
             notification was silently dropped because is_configured()
             failed before _deliver() ever ran, so nothing was queued
             for retry_pending_notifications() to pick up later).

        Only case 2 should queue a notification_failures row - see
        notify_new_order()/notify_new_deal() below."""
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        return bool(token and self._collect_raw_chat_ids())

    @staticmethod
    def _collect_raw_chat_ids() -> list[str]:
        """Merge TELEGRAM_CHAT_ID (legacy, single) with
        TELEGRAM_CHAT_ID_1..TELEGRAM_CHAT_ID_10 into one deduplicated,
        order-preserved list of raw (unparsed) chat id strings. Blank
        values are skipped."""
        raw_ids: list[str] = []
        legacy = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if legacy:
            raw_ids.append(legacy)
        for i in range(1, 11):
            value = os.getenv(f"TELEGRAM_CHAT_ID_{i}", "").strip()
            if value:
                raw_ids.append(value)

        seen: set[str] = set()
        unique: list[str] = []
        for raw in raw_ids:
            if raw not in seen:
                seen.add(raw)
                unique.append(raw)
        return unique

    @staticmethod
    def _collect_raw_chat_names() -> dict[str, str]:
        """Optional display names for chat ids, read from
        TELEGRAM_CHAT_NAME_1..10 (paired with TELEGRAM_CHAT_ID_1..10 by
        index) plus TELEGRAM_CHAT_NAME for the legacy single
        TELEGRAM_CHAT_ID. Purely cosmetic - used only to say *who*
        pulled a /report in the broadcast notice added below (client
        request 2026-09); a chat id with no configured name just falls
        back to showing the raw id (see _display_name()). Keyed by the
        raw (unparsed) chat id string so lookups work whether the id
        ended up numeric or "@channel_username"."""
        names: dict[str, str] = {}
        legacy_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        legacy_name = os.getenv("TELEGRAM_CHAT_NAME", "").strip()
        if legacy_id and legacy_name:
            names[legacy_id] = legacy_name
        for i in range(1, 11):
            chat_id_raw = os.getenv(f"TELEGRAM_CHAT_ID_{i}", "").strip()
            name = os.getenv(f"TELEGRAM_CHAT_NAME_{i}", "").strip()
            if chat_id_raw and name:
                names[chat_id_raw] = name
        return names

    def _display_name(self, chat_id: Union[int, str]) -> str:
        """Human-readable label for a chat id, for the /report broadcast
        notice - the configured TELEGRAM_CHAT_NAME_N if there is one,
        otherwise the raw chat id itself."""
        return self._chat_names.get(str(chat_id), str(chat_id))

    @staticmethod
    def _owner_chat_ids() -> set[str]:
        """Chat ids whose report pulls are NOT announced to the others
        (TELEGRAM_OWNER_CHAT_IDS, comma-separated; unset = Etesami's
        775753176; set it blank to announce everyone's reports)."""
        raw = os.getenv("TELEGRAM_OWNER_CHAT_IDS")
        if raw is None:
            raw = "775753176"
        return {part.strip() for part in raw.split(",") if part.strip()}

    def _broadcast_report_notice(
        self, requester_chat_id: Union[int, str], requester_name: str, period_line: str
    ) -> None:
        """Tells every OTHER configured recipient that `requester_name`
        just pulled a custom /report for `period_line` (client request
        2026-09 - "بنویسه فلانی ریپورت گرفته"). Deliberately its own
        small fan-out (not _send(), which targets every chat id
        including the requester) since the requester already has the
        report itself via _edit_message() and doesn't need this notice
        too. Same per-recipient isolation as _send(): one failed
        broadcast must never block the others, and must never affect
        the report the requester already received."""
        # The owner pulls reports all the time and doesn't want the others
        # told each time (client request 2026-11): no notice at all when the
        # requester is one of TELEGRAM_OWNER_CHAT_IDS (default: Etesami).
        if str(requester_chat_id) in self._owner_chat_ids():
            return
        text = f"🔔 {requester_name} گزارش زیر را دریافت کرد:\n{period_line}"
        for chat_id in self._chat_ids:
            if chat_id == requester_chat_id:
                continue
            try:
                self._post_message(chat_id, text)
            except TelegramError as exc:
                log.error(
                    "telegram: failed to broadcast report notice to chat_id=%r: %s",
                    chat_id, exc,
                )
            except Exception:  # pragma: no cover - defensive
                log.exception(
                    "telegram: unexpected error broadcasting report notice to chat_id=%r",
                    chat_id,
                )

    # ------------------------------------------------------------------
    # Per-order notification (Requirement 1)
    # ------------------------------------------------------------------
    def notify_new_order(self, order, deal_id: str, repository: Repository) -> None:
        """Send the Persian RTL "new order" message. `order` is a
        NormalizedOrder; `deal_id` is the Didar Deal Id returned by
        didar.sync_order() - used only for logging here, since the
        message format itself doesn't reference the Didar deal id. Safe
        to call with unconfigured credentials - silently no-ops.

        `repository` is required (unlike before this rewrite) so a send
        failure can be queued for retry via `_deliver()` instead of
        being silently lost forever - see this module's docstring for
        why that used to happen: by the time this is ever called,
        `Repository.mark_synced()`/`mark_deal_notified()` have already
        run, so nothing else in the system would ever retry it.

        CONFIRMED PRODUCTION GAP (2026-09): is_configured() failing
        (e.g. a transient timeout on its own getMe() reachability
        check, not missing credentials) used to make this method
        return here, before _deliver() - and therefore
        record_notification_failure() - ever ran, so the message was
        lost with nothing for retry_pending_notifications() to pick up
        later, even though the order's Didar deal was created fine.
        Now queued directly via _has_credentials() below whenever
        credentials are actually present, so the next poll cycle's
        retry_pending_notifications() (which re-checks is_configured()
        itself) delivers it as soon as Telegram is reachable again."""
        # Before the Telegram checks: Bale must not depend on Telegram being up.
        bale_outbox.mirror(
            repository,
            f"order:{order.source}:{order.source_order_id}",
            lambda: self._format_new_order_message(order),
        )
        if not self.is_configured():
            if self._has_credentials():
                message = self._format_new_order_message(order)
                ref_id = f"order:{order.source}:{order.source_order_id}"
                log.error(
                    "telegram: not reachable right now - queuing per-order "
                    "notification for %s order %s (deal %s) for retry",
                    order.source, order.source_order_id, deal_id,
                )
                repository.record_notification_failure(
                    ref_id, message, "telegram unreachable (is_configured() failed)"
                )
            return
        message = self._format_new_order_message(order)
        ref_id = f"order:{order.source}:{order.source_order_id}"
        description = (
            f"per-order notification for {order.source} order "
            f"{order.source_order_id} (deal {deal_id})"
        )
        self._deliver(ref_id, message, repository, description)

    def _format_new_order_message(self, order) -> str:
        """Build the exact message body specified for Requirement 1."""
        emoji, platform_name = _PLATFORM_DISPLAY.get(order.source, ("⚪", order.source))
        customer = order.customer_full_name or "نامشخص"

        item_lines = []
        for index, item in enumerate(order.items, start=1):
            item_lines.append(f"{_emoji_number(index)} {item.title}")
            item_lines.append(
                f"   └─ {_format_rial(item.unit_price)} ریال × {item.quantity}"
            )
        items_block = "\n".join(item_lines) if item_lines else "—"

        products_total = sum((i.final_price for i in order.items), Decimal("0"))

        # FIXED SHIPPING FEE: REMOVED ENTIRELY 2026-09 for every source
        # (Digikala, then Faraz Honar - see src/shipping_fees.py's
        # module docstring for the history). shipping_fee_rial() now
        # always returns None, so this always falls through to the
        # real order.shipping_cost in Rial, with order.total_price as
        # the grand total - same real figures every source's adapter
        # already reads from its own API.
        fixed_fee_rial = shipping_fee_rial(order)
        if fixed_fee_rial is not None:
            shipping_display = f"{_format_rial(fixed_fee_rial)} ریال"
            grand_total = products_total + fixed_fee_rial
        else:
            shipping = order.shipping_cost if order.shipping_cost is not None else Decimal("0")
            shipping_display = f"{_format_rial(shipping)} ریال"
            if order.source == "tapsishop":
                # Tapsi's total_price is its own finalPrice and it is not
                # confirmed whether that already includes shipping - kept
                # as the API reports it.
                grand_total = order.total_price
            else:
                # Client request 2026-10: the grand total is products +
                # shipping. Every other adapter's total_price is the sum
                # of the items only (no shipping), which made "مبلغ کل"
                # equal "مبلغ محصولات" (seen on a Digikala order).
                grand_total = products_total + shipping

        when = self._format_jalali_datetime(order.created_at)

        # Compact layout (client request, 2026-12): platform + customer on
        # the first two lines, no title / "ثبت موفق" / hashtag lines and no
        # field captions for platform, customer and products.
        return (
            f"{emoji} {platform_name}\n"
            f"👤 {customer}\n"
            "\n"
            f"{items_block}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💰 مبلغ محصولات:\n"
            f"{_format_rial(products_total)} ریال\n"
            "🚚 ارسال:\n"
            f"{shipping_display}\n"
            "💳 مبلغ کل:\n"
            f"{_format_rial(grand_total)} ریال\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "\n"
            f"🕐 {when}"
        )

    # ------------------------------------------------------------------
    # Digikala warehouse (FBD, "ارسال به انبار دیجی‌کالا") notification
    # (2026-10). FBD items are not customer orders (no customer, not
    # counted in reports - see marketplaces/warehouse_base.py), so they
    # get their own message and are deliberately NOT in _PLATFORM_DISPLAY
    # (that map also feeds the report titles/emoji lookups).
    # ------------------------------------------------------------------
    def notify_new_warehouse_shipment(self, item, deal_id: str, repository: Repository) -> None:
        """Send the Persian RTL message for a newly synced FBD item.
        `item` is a WarehouseShipmentItem; `deal_id` is the Didar Deal Id
        (logging only). Same fire-and-forget + retry-queue contract as
        notify_new_order(): never raises, and a send failure (or an
        unreachable Telegram) is queued via the notification_failures
        table under a stable ref_id so retry_pending_notifications()
        delivers it later. Safe with unconfigured credentials - no-op."""
        ref_id = f"warehouse:{item.source}:{item.source_shipment_id}"
        description = (
            f"warehouse notification for {item.source} item "
            f"{item.source_shipment_id} (deal {deal_id})"
        )
        bale_outbox.mirror(
            repository, ref_id, lambda: self._format_new_warehouse_message(item)
        )
        try:
            if not self.is_configured():
                if self._has_credentials():
                    message = self._format_new_warehouse_message(item)
                    log.error(
                        "telegram: not reachable right now - queuing %s for retry",
                        description,
                    )
                    repository.record_notification_failure(
                        ref_id, message, "telegram unreachable (is_configured() failed)"
                    )
                return
            message = self._format_new_warehouse_message(item)
            self._deliver(ref_id, message, repository, description)
        except Exception:  # pragma: no cover - defensive, must never break the sync
            log.exception("telegram: failed to build/send %s", description)

    def _format_new_warehouse_message(self, item) -> str:
        total = item.unit_price * item.quantity
        when = self._format_jalali_datetime(item.created_at)
        lines = [
            "🔴 دیجی‌کالا (ارسال به انبار)",
            "📦 محصول:",
            f"{item.product_title}",
            f"└─ {_format_rial(item.unit_price)} ریال × {item.quantity}",
        ]
        if item.order_id:
            lines += ["🔢 شماره سفارش دیجی‌کالا:", f"{item.order_id}"]
        lines += [
            "━━━━━━━━━━━━━━━━━━━━",
            "💳 مبلغ کل:",
            f"{_format_rial(total)} ریال",
            "━━━━━━━━━━━━━━━━━━━━",
            f"🕐 {when}",
        ]
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # "Any deal" notification - every Deal registered in Didar, manual
    # or automatic (client requirement, 2026-09; see
    # src/didar/deal_poller.py for how these are discovered/deduped)
    # ------------------------------------------------------------------
    def notify_new_deal(self, deal: "NewDealInfo", repository: Repository) -> None:
        """Send the Persian RTL "new deal" message for a Deal detected
        by DidarDealPoller - i.e. ANY deal that showed up in Didar,
        regardless of whether a human typed it in by hand or this
        program's own SyncEngine created it from a marketplace order.

        Deals SyncEngine itself creates are marked notified up front
        (see Repository.mark_deal_notified(), called from
        sync_engine.py right before notify_new_order()) so they reach
        Telegram exactly once - via notify_new_order() above, with the
        full order/money breakdown - never a second time through this
        generic path. Safe to call with unconfigured credentials -
        silently no-ops, same as every other public method here.

        `repository` - see notify_new_order()'s docstring: a failed
        send here is queued for retry rather than lost, and this path
        specifically has NO other safety net at all if the send fails,
        since DidarDealPoller already marked the deal notified before
        handing it to this method (see main.py's _poll_new_deals).

        Same is_configured()-vs-_has_credentials() distinction as
        notify_new_order() above (2026-09 fix): a transient getMe()
        timeout here must still queue for retry, not silently drop the
        message - see that method's docstring for the confirmed
        production incident this addresses.
        """
        bale_outbox.mirror(
            repository, f"deal:{deal.deal_id}", lambda: self._format_new_deal_message(deal)
        )
        if not self.is_configured():
            if self._has_credentials():
                message = self._format_new_deal_message(deal)
                ref_id = f"deal:{deal.deal_id}"
                log.error(
                    "telegram: not reachable right now - queuing new-deal "
                    "notification for deal %s for retry",
                    deal.deal_id,
                )
                repository.record_notification_failure(
                    ref_id, message, "telegram unreachable (is_configured() failed)"
                )
            return
        message = self._format_new_deal_message(deal)
        ref_id = f"deal:{deal.deal_id}"
        description = f"new-deal notification for deal {deal.deal_id}"
        self._deliver(ref_id, message, repository, description)

    def _format_new_deal_message(self, deal: "NewDealInfo") -> str:
        """Manual-entry counterpart to _format_new_order_message() -
        client request 2026-09 follow-up: same box layout/emoji style
        as the automatic order message, title text is the only
        intentional difference ("پیام دوم باید مثل پیام اول باشه فقط
        تایتلش فرق کنه").

        TWO fields the automatic message has that this one CANNOT
        show for real, confirmed against Didar's own documented
        response shape (see DidarDealClient.get_won_stats()'s
        docstring):
          - a per-product quantity/price breakdown - POST
            /deal/getdealdetail never returns DealItems, for ANY deal
            (manual or automatic), so there is no API call this
            project could make to read it back once the deal exists.
            The "محصولات" line below shows the Deal's own Title
            instead - the only line-item text Didar actually returns -
            rather than inventing quantities/prices that were never
            entered anywhere this program can read.
          - a shipping figure - same reason, never round-trips through
            Didar. Left out entirely rather than guessed as 0.
        Because of that, "مبلغ کل" here is Deal.Price as a single
        number, not products+shipping added together like the
        automatic message (there is no reliable split to add).

        پلتفرم is NewDealInfo.platform_label (best-effort - see
        DidarDealPoller._deal_info_from_detail()'s docstring on why
        this isn't guaranteed) matched against this project's own
        known marketplace titles for the matching emoji; an
        unrecognized label falls back to a plain 🟡 with the raw label
        text, and no label at all falls back to "نامشخص" - a human
        typing a deal into Didar by hand isn't required to pick a
        marketplace Label."""
        if deal.platform_label:
            emoji = _PLATFORM_EMOJI_BY_TITLE.get(deal.platform_label, "🟡")
            platform_name = deal.platform_label
        else:
            emoji, platform_name = "🟡", "نامشخص"

        when = self._format_jalali_datetime(deal.register_time)
        reference = f"#{deal.code}" if deal.code else deal.deal_id

        return (
            "🟡 سفارش جدید در دیدار به صورت دستی ثبت شد\n"
            "🛍 پلتفرم:\n"
            f"{emoji} {platform_name}\n"
            "👤 مشتری:\n"
            f"{deal.customer_name or 'نامشخص'}\n"
            "📦 محصولات:\n"
            f"{deal.title}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💳 مبلغ کل:\n"
            f"{_format_rial(deal.price)} ریال\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🕐 {when}\n"
            "🟡 ثبت دستی در دیدار\n"
            f"شناسه معامله: {reference}\n"
            f"#{platform_name}"
        )

    def _format_jalali_datetime(self, dt: Optional[datetime]) -> str:
        """Iran-local "YYYY/MM/DD — HH:MM" in Persian digits, matching the
        feature request's example (۱۴۰۵/۰۶/۰۹ — ۱۸:۴۲). `dt` is assumed
        UTC if naive (matches how NormalizedOrder.created_at is produced);
        None falls back to the current time."""
        if dt is None:
            local = datetime.now(timezone.utc).astimezone(IRAN_TZ)
        else:
            local = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
            local = local.astimezone(IRAN_TZ)
        jalali = jdatetime.date.fromgregorian(date=local.date())
        text = f"{_jalali_date_str(jalali)} — {local.hour:02d}:{local.minute:02d}"
        return _to_persian_digits(text)

    # ------------------------------------------------------------------
    # Aggregate reports (Requirements 2-4)
    # ------------------------------------------------------------------
    def check_and_send_reports(self, repository: Repository, source_names: list[str]) -> None:
        """Called once per poll cycle from main.py's _poll_cycle(). Detects
        whether the Iran-local day / Iranian week (Saturday-Friday) / Jalali
        month has just rolled over and, if so, sends the report for the
        period that just ended - exactly once, via persisted markers in
        the repository. Runs its rollover bookkeeping even when Telegram
        isn't configured (so markers don't silently drift and cause a
        backlog to fire the day credentials are finally set), but only
        the actual send is skipped while unconfigured - see
        _send_daily_report/_send_weekly_report/_send_monthly_report."""
        try:
            now_local = datetime.now(timezone.utc).astimezone(IRAN_TZ)
            today = jdatetime.date.fromgregorian(date=now_local.date())
        except Exception:
            log.exception("telegram: failed to compute Iran-local Jalali date")
            return

        self._check_daily_rollover(repository, source_names, today)
        self._check_weekly_rollover(repository, source_names, today)
        self._check_monthly_rollover(repository, source_names, today)
        self._check_yearly_rollover(repository, source_names, today)

    def _check_daily_rollover(self, repository, source_names, today) -> None:
        key = _jalali_key(today)
        marker = repository.get_report_marker("day")
        if marker is None:
            # First run ever - nothing to report retroactively for.
            repository.set_report_marker("day", key)
            return
        if marker == key:
            return
        self._send_daily_report(repository, source_names, _jalali_from_key(marker))
        repository.set_report_marker("day", key)

    def _check_weekly_rollover(self, repository, source_names, today) -> None:
        anchor = today - timedelta(days=_iranian_weekday(today))  # this week's Saturday
        key = _jalali_key(anchor)
        marker = repository.get_report_marker("week")
        if marker is None:
            repository.set_report_marker("week", key)
            return
        if marker == key:
            return
        self._send_weekly_report(repository, source_names, _jalali_from_key(marker))
        repository.set_report_marker("week", key)

    def _check_monthly_rollover(self, repository, source_names, today) -> None:
        key = f"{today.year:04d}-{today.month:02d}"
        marker = repository.get_report_marker("month")
        if marker is None:
            repository.set_report_marker("month", key)
            return
        if marker == key:
            return
        year_str, month_str = marker.split("-")
        ended_month_first_day = jdatetime.date(int(year_str), int(month_str), 1)
        self._send_monthly_report(repository, source_names, ended_month_first_day)
        repository.set_report_marker("month", key)

    def _check_yearly_rollover(self, repository, source_names, today) -> None:
        key = f"{today.year:04d}"
        marker = repository.get_report_marker("year")
        if marker is None:
            repository.set_report_marker("year", key)
            return
        if marker == key:
            return
        ended_year_first_day = jdatetime.date(int(marker), 1, 1)
        self._send_yearly_report(repository, source_names, ended_year_first_day)
        repository.set_report_marker("year", key)

    def _window_period_line(
        self, since: datetime, until: datetime, *, until_is_exclusive: bool = False,
    ) -> str:
        """The period header EVERY aggregate report uses (client request,
        2026-12): "🚀 از <date — HH:MM>" / "🏁 تا <date — HH:MM>", one per
        line so each stays readable on a phone. Calendar reports (daily/
        weekly/monthly/yearly/custom) query [since, next midnight), so they
        pass until_is_exclusive=True to print the last minute that is
        really inside the window (۲۳:۵۹) instead of the next day's ۰۰:۰۰;
        the on-demand "until now" reports print `until` as-is."""
        shown_until = until - timedelta(minutes=1) if until_is_exclusive else until
        return (
            f"🚀 از {self._format_jalali_datetime(since)}\n"
            f"🏁 تا {self._format_jalali_datetime(shown_until)}"
        )

    def _build_channel_report(
        self, title: str, period_line: str, since: datetime, until: datetime,
    ) -> tuple[str, DealChannelReport]:
        """THE single path every aggregate report (daily/weekly/monthly/
        yearly AND the custom-range /report picker) takes: Deal-level,
        per-Channel numbers from DidarDealClient.get_channel_report()
        formatted by format_channel_report() - see
        src/didar/deal_channel_report.py for the rules (each Deal once,
        Deal.Price only, Total == sum of Channels + "سایر"). The
        callers below only choose `title` and the [since, until)
        window. Raises DealReportError - never returns zeros - if Didar
        can't be queried completely, so a wrong report is never sent.
        (Replaces _aggregate_live/_aggregate_live_breakdown, which were
        two separate per-label implementations.)"""
        didar_client = self._get_didar_client()
        if didar_client is None:
            raise DealReportError("no Didar client available")
        report = didar_client.get_channel_report(since, until)
        return format_channel_report(title, period_line, report, _format_rial), report

    def _aggregate_new_stage_breakdown(
        self, repository: Repository, since: datetime, until: datetime | None = None
    ) -> tuple[NewStageBreakdown, list[tuple[str, NewStageBreakdown]]]:
        """Overall total AND a per-Deal-Label-title breakdown of the local
        "مشتری جدید" pipeline-stage history
        (`Repository.get_new_stage_deals()` -
        `new_customer_stage_deals`, step 3 of that feature - see the
        table's docstring in `db/repository.py`). Unlike
        `_build_channel_report` above, this makes no Didar API call - it
        reads purely from the local append-only log.

        `label_title` rows with no resolved label (deal seen before its
        Label could be looked up, or the Deal genuinely has none) are
        grouped under a literal "بدون لیبل" ("no label") bucket rather
        than being dropped, so the overall total in `count`/`total`
        always matches the sum of every row in the window. A `None`
        `amount` (see `record_new_stage_deal`'s docstring) still counts
        toward `count` but contributes `Decimal("0")` to `total`, same
        as a genuinely-zero-amount deal - there is no way to distinguish
        "unknown amount" from "amount confirmed as zero" from this
        table alone, and undercounting `count` for a deal that
        definitely happened would be worse than treating it as zero
        value.

        `per_label` preserves first-seen label order (the order
        `get_new_stage_deals()` itself returns, which is insertion
        order) rather than alphabetical or by-total sorting, matching
        `_aggregate_live_breakdown`'s "order matches whatever the
        underlying source returns" convention above.
        """
        deals = repository.get_new_stage_deals(since, until)

        total_count = 0
        total_amount = Decimal("0")
        label_order: list[str] = []
        per_label: dict[str, NewStageBreakdown] = {}

        for deal in deals:
            label = deal.label_title or "بدون لیبل"
            amount = Decimal(str(deal.amount)) if deal.amount is not None else Decimal("0")

            total_count += 1
            total_amount += amount

            if label not in per_label:
                label_order.append(label)
                per_label[label] = NewStageBreakdown()
            current = per_label[label]
            per_label[label] = NewStageBreakdown(
                count=current.count + 1, total=current.total + amount
            )

        total = NewStageBreakdown(count=total_count, total=total_amount)
        breakdown = [(label, per_label[label]) for label in label_order]
        return total, breakdown

    def _aggregate(self, repository, source_names, since, until=None):
        products = shipping = total = count = 0
        for source in source_names:
            p, s, t, c = repository.get_amount_stats_since(source, since, until)
            products += p
            shipping += s
            total += t
            count += c
        return products, shipping, total, count

    def _format_report_message(
        self, title_line: str, box_label: str, period_line: str,
        products: int, shipping: int, total: int, count: int,
    ) -> str:
        """Not called by any report path any more (see the module
        docstring's "unused by any report now" note) - kept only so
        Repository.get_amount_stats_since()'s local/historical figures
        stay formattable if ever needed again. No average-per-order
        line (there never was one - see test_format_report_message_*
        in tests/test_telegram.py)."""
        return (
            f"{title_line}\n"
            f"{_boxed_title(box_label)}\n"
            f"{period_line}\n"
            "🛒 تعداد سفارش‌های موفق\n"
            f"└─ {count} سفارش\n"
            "💰 مبلغ فروش محصولات\n"
            f"└─ {_format_rial(products)} ریال\n"
            "🚚 مجموع هزینه ارسال\n"
            f"└─ {_format_rial(shipping)} ریال\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💳 مجموع فروش\n"
            f"└─ {_format_rial(total)} ریال\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🟢 همه سفارش‌ها با موفقیت\n"
            "در دیدار ثبت شده‌اند.\n"
            "#گزارش"
        )

    def _send_daily_report(self, repository, source_names, day) -> None:
        if not self.is_configured():
            return
        try:
            since = _iran_midnight_utc(day)
            until = _iran_midnight_utc(day + timedelta(days=1))
            period_line = self._window_period_line(since, until, until_is_exclusive=True)
            message, _report = self._build_channel_report(
                "📊 گزارش روزانه", period_line, since, until,
            )
            self._send(message)
            log.info("telegram: sent daily report for %s", _jalali_key(day))
        except DealReportError as exc:
            log.error("telegram: daily report NOT sent - Didar data incomplete: %s", exc)
        except TelegramError as exc:
            log.error("telegram: failed to send daily report: %s", exc)
        except Exception:
            log.exception("telegram: unexpected error sending daily report")

    def _send_weekly_report(self, repository, source_names, week_start) -> None:
        if not self.is_configured():
            return
        try:
            week_end = week_start + timedelta(days=6)  # Friday
            since = _iran_midnight_utc(week_start)
            until = _iran_midnight_utc(week_end + timedelta(days=1))
            period_line = self._window_period_line(since, until, until_is_exclusive=True)
            message, _report = self._build_channel_report(
                "📊 گزارش هفتگی", period_line, since, until,
            )
            self._send(message)
            log.info(
                "telegram: sent weekly report %s..%s",
                _jalali_key(week_start), _jalali_key(week_end),
            )
        except DealReportError as exc:
            log.error("telegram: weekly report NOT sent - Didar data incomplete: %s", exc)
        except TelegramError as exc:
            log.error("telegram: failed to send weekly report: %s", exc)
        except Exception:
            log.exception("telegram: unexpected error sending weekly report")

    def _send_monthly_report(self, repository, source_names, month_first_day) -> None:
        if not self.is_configured():
            return
        try:
            if month_first_day.month == 12:
                next_month_first = jdatetime.date(month_first_day.year + 1, 1, 1)
            else:
                next_month_first = jdatetime.date(month_first_day.year, month_first_day.month + 1, 1)
            since = _iran_midnight_utc(month_first_day)
            until = _iran_midnight_utc(next_month_first)
            period_line = self._window_period_line(since, until, until_is_exclusive=True)
            message, _report = self._build_channel_report(
                "📊 گزارش ماهانه", period_line, since, until,
            )
            self._send(message)
            log.info("telegram: sent monthly report for %04d-%02d",
                      month_first_day.year, month_first_day.month)
        except DealReportError as exc:
            log.error("telegram: monthly report NOT sent - Didar data incomplete: %s", exc)
        except TelegramError as exc:
            log.error("telegram: failed to send monthly report: %s", exc)
        except Exception:
            log.exception("telegram: unexpected error sending monthly report")

    def _send_yearly_report(self, repository, source_names, year_first_day) -> None:
        if not self.is_configured():
            return
        try:
            next_year_first = jdatetime.date(year_first_day.year + 1, 1, 1)
            since = _iran_midnight_utc(year_first_day)
            until = _iran_midnight_utc(next_year_first)
            period_line = self._window_period_line(since, until, until_is_exclusive=True)
            message, _report = self._build_channel_report(
                "📊 گزارش سالانه", period_line, since, until,
            )
            self._send(message)
            log.info("telegram: sent yearly report for %04d", year_first_day.year)
        except DealReportError as exc:
            log.error("telegram: yearly report NOT sent - Didar data incomplete: %s", exc)
        except TelegramError as exc:
            log.error("telegram: failed to send yearly report: %s", exc)
        except Exception:
            log.exception("telegram: unexpected error sending yearly report")

    # ------------------------------------------------------------------
    # Interactive /report command - custom Jalali date-range picker
    # (see the "Custom-range report picker" comment near the top of
    # this file for the design rationale)
    # ------------------------------------------------------------------
    def poll_updates(self, repository: Repository, source_names: list[str]) -> None:
        """Poll Telegram for new messages/button presses and drive the
        /report date-range picker. Called every few seconds from its
        own dedicated scheduler job in main.py - deliberately NOT
        folded into the main _poll_cycle() (which runs every
        settings.poll_interval_seconds, e.g. every 2 minutes by
        default): that cadence would make every button press feel
        broken. Short polling (timeout=0) rather than Telegram's own
        long-poll support - simpler, and at a few-second job interval
        the extra API calls cost nothing for a single-bot, low-traffic
        setup like this one.

        Best-effort like every other public method on this class: any
        failure is logged and swallowed so a Telegram/network hiccup
        here can never affect order syncing or the other scheduled
        jobs. The update offset is persisted via Repository's
        report_progress table (get/set_report_marker) under a
        dedicated marker key - reusing that table rather than adding a
        new one just for one integer.
        """
        if not self.is_configured():
            return
        if self.sms_batch is not None:
            try:
                self.sms_batch.ensure_menu(repository)
            except Exception:
                log.exception("telegram: could not push the SMS menu")
        try:
            marker = repository.get_report_marker(_UPDATE_OFFSET_MARKER)
            if marker is None:
                # First run ever - there was no update handling at all
                # before this feature existed, so the getUpdates
                # backlog could hold months of unrelated updates.
                # Fast-forward past all of it (offset=-1 asks Telegram
                # for only the single most recent update) instead of
                # processing a huge stale backlog on the first poll.
                payload = self._request(self._client, "getUpdates", offset=-1, timeout=0)
                results = payload.get("result", [])
                seed = results[-1]["update_id"] if results else 0
                repository.set_report_marker(_UPDATE_OFFSET_MARKER, str(seed))
                return

            payload = self._request(
                self._client, "getUpdates",
                offset=int(marker) + 1, timeout=0,
                allowed_updates=["message", "callback_query"],
            )
        except TelegramError as exc:
            log.warning("telegram: getUpdates failed: %s", exc)
            return
        except Exception:
            log.exception("telegram: unexpected error polling for updates")
            return

        max_update_id = None
        for update in payload.get("result", []):
            max_update_id = update["update_id"]
            try:
                self._handle_report_update(update, repository, source_names)
            except Exception:
                log.exception(
                    "telegram: failed to handle update %s", update.get("update_id")
                )
        if max_update_id is not None:
            repository.set_report_marker(_UPDATE_OFFSET_MARKER, str(max_update_id))

    def _handle_report_update(
        self, update: dict, repository: Repository, source_names: list[str]
    ) -> None:
        if "callback_query" in update:
            self._handle_report_callback(update["callback_query"], repository, source_names)
        elif "message" in update:
            self._handle_report_message(update["message"], repository)

    def _handle_report_message(self, message: dict, repository: Optional[Repository] = None) -> None:
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        # Only the operator's own configured chat(s) can pull sales
        # figures this way - Telegram usernames are public, so anyone
        # who finds the bot and messages it is silently ignored, same
        # as if this handler didn't exist. (A recipient configured as
        # "@channel_username" can still RECEIVE reports but can't drive
        # the picker: Telegram sends the numeric chat id in updates,
        # never the @username - fine, since this bot is used from the
        # operator's own private chat, not a broadcast channel.)
        if chat_id not in self._chat_ids:
            return
        text = (message.get("text") or "").strip()
        # Customer-SMS button / the IP answer (operators only; src/sms_batch.py).
        if self.sms_batch is not None and repository is not None:
            if self.sms_batch.handle_message(chat_id, text, repository):
                return
        command = text.split("@", 1)[0].split()[0] if text else ""
        # The persistent bottom-menu button (_report_reply_keyboard())
        # sends its label back as plain message text, not a callback -
        # so it starts the exact same picker as typing /report by hand.
        if command == "/report" or text in _CUSTOM_REPORT_BUTTON_TEXTS:
            reply_markup = _report_year_keyboard(f"{_REPORT_CALLBACK_PREFIX}sy")
            self._send_message_with_keyboard(
                chat_id, "📅 سال شروع بازه را انتخاب کنید:", reply_markup
            )
        elif text in _ROLLING_REPORTS:
            self._send_rolling_report(chat_id, text)
        elif command == "/start":
            self._send_start_menu(chat_id)

    def _reply_keyboard_for(self, chat_id) -> dict:
        """The persistent bottom menu for one chat: the report buttons for
        everyone, plus the customer-SMS button for its operators only."""
        extra = self.sms_batch.keyboard_rows(chat_id) if self.sms_batch else []
        return _report_reply_keyboard(extra)

    def _send_start_menu(self, chat_id) -> None:
        """What /start does - also what the "🚀 شروع" button under the
        update announcement (scripts/send_update_announcement.py,
        callback "rpt:start") does, so pressing that button is exactly
        the same as typing /start.

        Pins the persistent bottom menu first (its own sendMessage,
        since a ReplyKeyboardMarkup and an inline keyboard can't share
        one message) so the button-grid look is there from the very
        first screen, then sends the welcome text with its usual inline
        "begin" button as a second, immediate way in."""
        self._send_message_with_keyboard(
            chat_id, "منوی بات:", self._reply_keyboard_for(chat_id)
        )
        self._send_message_with_keyboard(
            chat_id,
            "👋 سلام و خوش‌آمدید!\n\n"
            "این بات گزارش فروش رو به‌صورت زنده و لحظه‌ای "
            "از سیستم براتون می‌سازه.\n\n"
            "از دکمه‌های پایین صفحه، گزارش امروز، ۷ روز یا ۳۰ روز گذشته "
            "رو بگیرید، یا با «📊 گزارش دلخواه» هر بازه‌ای که "
            "خواستید انتخاب کنید 👇",
            _report_start_keyboard(),
        )

    def _handle_report_callback(
        self, query: dict, repository: Repository, source_names: list[str]
    ) -> None:
        query_id = query.get("id")
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        message_id = message.get("message_id")
        data = query.get("data") or ""

        if (
            self.sms_batch is not None
            and chat_id in self._chat_ids
            and data.startswith("sms:")
        ):
            self._answer_callback_query(query_id)
            self.sms_batch.handle_callback(chat_id, data, repository)
            return

        if chat_id not in self._chat_ids or not data.startswith(_REPORT_CALLBACK_PREFIX):
            self._answer_callback_query(query_id)
            return

        parts = data[len(_REPORT_CALLBACK_PREFIX):].split(":")
        action = parts[0] if parts else ""
        try:
            if action == "begin":
                self._edit_message(
                    chat_id, message_id, "📅 سال شروع بازه را انتخاب کنید:",
                    _report_year_keyboard(f"{_REPORT_CALLBACK_PREFIX}sy"),
                )
            elif action == "start":
                # "🚀 شروع" under the update announcement == /start.
                # The announcement's own button is removed (an edit
                # without reply_markup drops the inline keyboard) so
                # it can't be pressed twice.
                self._edit_message(chat_id, message_id, "✅ منوی جدید فعال شد 👇")
                self._send_start_menu(chat_id)
            elif action == "cancel":
                self._edit_message(
                    chat_id, message_id,
                    "❌ انتخاب بازه لغو شد.\n\n"
                    "هر وقت خواستید، با دکمه‌ی زیر یک گزارش تازه بسازید 👇",
                    _report_start_keyboard(),
                )
            elif action == "sy":
                year = int(parts[1])
                self._edit_message(
                    chat_id, message_id, "📅 ماه شروع بازه را انتخاب کنید:",
                    _report_month_keyboard(f"{_REPORT_CALLBACK_PREFIX}sm:{year}"),
                )
            elif action == "sm":
                year, month = int(parts[1]), int(parts[2])
                self._edit_message(
                    chat_id, message_id, "📅 روز شروع بازه را انتخاب کنید:",
                    _report_day_keyboard(
                        f"{_REPORT_CALLBACK_PREFIX}sd:{year}:{month}", year, month
                    ),
                )
            elif action == "sd":
                year, month, day = int(parts[1]), int(parts[2]), int(parts[3])
                start_date = jdatetime.date(year, month, day)
                start_key = _jalali_key(start_date)
                self._edit_message(
                    chat_id, message_id,
                    f"✅ شروع بازه: {_jalali_date_str(start_date)}\n"
                    "📅 حالا سال پایان بازه را انتخاب کنید:",
                    _report_year_keyboard(f"{_REPORT_CALLBACK_PREFIX}ey:{start_key}"),
                )
            elif action == "ey":
                start_key, year = parts[1], int(parts[2])
                self._edit_message(
                    chat_id, message_id, "📅 ماه پایان بازه را انتخاب کنید:",
                    _report_month_keyboard(f"{_REPORT_CALLBACK_PREFIX}em:{start_key}:{year}"),
                )
            elif action == "em":
                start_key, year, month = parts[1], int(parts[2]), int(parts[3])
                self._edit_message(
                    chat_id, message_id, "📅 روز پایان بازه را انتخاب کنید:",
                    _report_day_keyboard(
                        f"{_REPORT_CALLBACK_PREFIX}ed:{start_key}:{year}:{month}", year, month
                    ),
                )
            elif action == "ed":
                start_key = parts[1]
                year, month, day = int(parts[2]), int(parts[3]), int(parts[4])
                self._send_custom_range_report(
                    chat_id, message_id, start_key,
                    jdatetime.date(year, month, day),
                    repository,
                )
            else:
                log.warning("telegram: unknown report-picker callback data %r", data)
        except (ValueError, IndexError):
            log.warning("telegram: malformed report-picker callback data %r", data)
            self._edit_message(
                chat_id, message_id,
                "⚠️ خطایی رخ داد.\n\nبرای تلاش دوباره روی دکمه‌ی زیر بزنید 👇",
                _report_start_keyboard(),
            )
        finally:
            self._answer_callback_query(query_id)

    def _get_didar_client(self) -> Optional["DidarDealClient"]:
        """Lazily constructs (and caches) the DidarDealClient used only
        by the custom-range /report picker (see
        _send_custom_range_report below) to query Didar live -
        deliberately separate from whatever DidarDealClient the
        SyncEngine itself uses, since TelegramNotifier has no other
        reason to depend on the sync pipeline's own instance. Returns
        None - never raises - if construction fails (e.g. Didar config
        missing), so a /report press degrades to "zero results" instead
        of crashing poll_updates()."""
        if self._didar_client is None:
            try:
                self._didar_client = DidarDealClient()
            except Exception:
                log.exception("telegram: failed to construct DidarDealClient for /report")
                return None
        return self._didar_client

    def _send_custom_range_report(
        self,
        chat_id,
        message_id,
        start_key: str,
        end_date: "jdatetime.date",
        repository: Repository,
    ) -> None:
        """Same shared aggregation and message layout as the daily/weekly/
        monthly/yearly reports (see _build_channel_report), just for
        whatever custom range the operator picked via the /report picker
        (client request, 2026-09) instead of a fixed calendar period.
        Doesn't depend on which marketplaces this local deployment has
        adapters/credentials for - Channels come from the Deals' own
        Didar labels."""
        start_date = _jalali_from_key(start_key)
        if end_date < start_date:
            self._edit_message(
                chat_id, message_id,
                "⚠️ تاریخ پایان نمی‌تواند قبل از تاریخ شروع باشد.\n\n"
                "برای تلاش دوباره روی دکمه‌ی زیر بزنید 👇",
                _report_start_keyboard(),
            )
            return
        since = _iran_midnight_utc(start_date)
        until = _iran_midnight_utc(end_date + timedelta(days=1))

        period_line = self._window_period_line(since, until, until_is_exclusive=True)
        try:
            message, report = self._build_channel_report(
                "📊 گزارش بازه دلخواه", period_line, since, until,
            )
        except DealReportError as exc:
            log.error("telegram: custom-range report NOT sent - Didar data incomplete: %s", exc)
            self._edit_message(
                chat_id, message_id,
                "⚠️ دریافت کامل اطلاعات از دیدار ناموفق بود؛ گزارش ارسال نشد.\n\n"
                "لطفاً کمی بعد دوباره تلاش کنید 👇",
                _report_start_keyboard(),
            )
            return
        self._edit_message(
            chat_id, message_id, f"{message}\n\n{_AUTO_DAILY_REPORT_NOTE}",
            _report_start_keyboard(),
        )
        log.info(
            "telegram: sent live custom-range report %s..%s (source: Didar CRM, "
            "%d deal(s) total)",
            start_key, _jalali_key(end_date), report.total.count,
        )
        # Let every other admin know who just pulled this report -
        # client request 2026-09 (see _broadcast_report_notice()).
        self._broadcast_report_notice(chat_id, self._display_name(chat_id), period_line)

    def _send_rolling_report(self, chat_id, button_text: str) -> None:
        """One of the three quick-report buttons (24h / 7d / 30d): a
        rolling window ending now, built by the same single path as every
        other aggregate report (_build_channel_report) and followed by
        _AUTO_DAILY_REPORT_NOTE. Fetching from Didar can take a few
        seconds, so a short "please wait" message goes out first and is
        edited into the report (or into an error) when done - it must
        ALWAYS end up as one of those two, never stay as "please wait".
        Never raises (called from poll_updates()'s update loop)."""
        title, window, _window_label = _ROLLING_REPORTS[button_text]
        until = datetime.now(timezone.utc)
        if window == _TODAY_WINDOW:
            # Today = from Iran-local midnight until now.
            local_now = until.astimezone(IRAN_TZ)
            since = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        else:
            since = until - window
        period_line = self._window_period_line(since, until)
        # Plain message, deliberately WITHOUT the reply keyboard: it is
        # edited into the report below, and a message that carries a
        # ReplyKeyboardMarkup is not reliably editable on Telegram's side
        # (the 2026-11 rollout showed "please wait" never turning into the
        # report). _finish_reply() also falls back to a new message if an
        # edit is refused for any reason.
        wait_id = self._send_plain_message(chat_id, "⏳ در حال دریافت گزارش از دیدار…")
        try:
            message, report = self._build_channel_report(title, period_line, since, until)
            final_text = f"{message}\n\n{_AUTO_DAILY_REPORT_NOTE}"
        except DealReportError as exc:
            log.error("telegram: %s NOT sent - Didar data incomplete: %s", title, exc)
            self._finish_reply(
                chat_id, wait_id,
                "⚠️ دریافت کامل اطلاعات از دیدار ناموفق بود؛ گزارش ارسال نشد.\n\n"
                "لطفاً کمی بعد دوباره تلاش کنید.",
            )
            return
        except Exception:
            log.exception("telegram: unexpected error building %s", title)
            self._finish_reply(
                chat_id, wait_id, "⚠️ خطایی رخ داد؛ لطفاً کمی بعد دوباره تلاش کنید."
            )
            return
        self._finish_reply(chat_id, wait_id, final_text)
        log.info(
            "telegram: sent live %s (source: Didar CRM, %d deal(s) total)",
            title, report.total.count,
        )
        # Same "who pulled a report" notice as the custom-range report.
        self._broadcast_report_notice(chat_id, self._display_name(chat_id), f"{title}\n{period_line}")

    def _send_plain_message(self, chat_id, text: str) -> Optional[int]:
        """sendMessage with no keyboard; returns the new message_id (needed
        to edit it later) or None on failure - never raises."""
        assert self._client is not None  # only called after is_configured()
        try:
            payload = self._request(self._client, "sendMessage", chat_id=chat_id, text=text)
            return payload.get("result", {}).get("message_id")
        except TelegramError as exc:
            log.error("telegram: failed to send message to chat_id=%r: %s", chat_id, exc)
            return None

    def _finish_reply(self, chat_id, message_id, text: str) -> None:
        """Edit the "please wait" message into `text`; if that message
        never got sent (message_id is None) OR Telegram refuses the edit,
        send `text` as a new message so the result is never lost."""
        if message_id is not None and self._edit_message(chat_id, message_id, text):
            return
        try:
            self._post_message(chat_id, text)
        except TelegramError as exc:
            log.error("telegram: failed to send report to chat_id=%r: %s", chat_id, exc)

    def _send_message_with_keyboard(
        self, chat_id: Union[int, str], text: str, reply_markup: dict
    ) -> Optional[int]:
        """sendMessage with an inline keyboard attached. Returns the new
        message's message_id (needed to edit it as the picker
        advances), or None on failure - callers must tolerate that,
        since a failed picker step must never raise into poll_updates()
        and break every later update in the same batch."""
        assert self._client is not None  # only called after is_configured()
        try:
            payload = self._request(
                self._client, "sendMessage",
                chat_id=chat_id, text=text, reply_markup=reply_markup,
            )
            return payload.get("result", {}).get("message_id")
        except TelegramError as exc:
            log.error(
                "telegram: failed to send report picker to chat_id=%r: %s", chat_id, exc
            )
            return None

    def _edit_message(
        self, chat_id, message_id, text: str, reply_markup: Optional[dict] = None
    ) -> bool:
        """editMessageText for one picker message - advances the picker
        in place instead of sending a new message at every step. Returns
        True if Telegram accepted the edit, False otherwise (never
        raises) - callers that must not lose the text (see
        _finish_reply) fall back to a new message on False."""
        if message_id is None:
            return False
        assert self._client is not None
        try:
            kwargs = {"chat_id": chat_id, "message_id": message_id, "text": text}
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            self._request(self._client, "editMessageText", **kwargs)
            return True
        except TelegramError as exc:
            log.error(
                "telegram: failed to edit report-picker message %s in chat_id=%r: %s",
                message_id, chat_id, exc,
            )
            return False

    def _answer_callback_query(self, callback_query_id: Optional[str]) -> None:
        """Clears the button's loading spinner. Best-effort - a failure
        here is cosmetic only (the button just keeps spinning briefly)
        and must never stop the rest of update handling."""
        if callback_query_id is None or self._client is None:
            return
        try:
            self._request(
                self._client, "answerCallbackQuery", callback_query_id=callback_query_id
            )
        except TelegramError as exc:
            log.debug("telegram: answerCallbackQuery failed (non-fatal): %s", exc)

    # ------------------------------------------------------------------
    # Retry queue for failed sends (2026-09 - see module docstring)
    # ------------------------------------------------------------------
    def _deliver(self, ref_id: str, text: str, repository: Repository, description: str) -> None:
        """Attempt to send `text` right now; on ANY failure, persist it
        to Repository's notification_failures table under `ref_id` so
        retry_pending_notifications() picks it up on a later poll cycle
        instead of the message being silently gone forever. `ref_id`
        must be stable and unique per logical notification (e.g.
        "order:<platform>:<source_order_id>" or "deal:<deal_id>") so a
        retry replaces the same queued row rather than piling up
        duplicates."""
        if settings.dry_run:
            # DRY_RUN (see config.Settings.dry_run docstring): never touch
            # the real chats during a manual side-by-side test - nothing
            # to queue for retry either, since no send was attempted.
            log.info("telegram: [DRY_RUN] would send %s (no real message sent)", description)
            return
        try:
            failed = self._send(text) or []
            self._queue_failed_recipients(repository, ref_id, text, failed)
            log.info("telegram: sent %s", description)
        except TelegramError as exc:
            log.error("telegram: failed to send %s: %s - queued for retry", description, exc)
            repository.record_notification_failure(ref_id, text, str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("telegram: unexpected error sending %s - queued for retry", description)
            repository.record_notification_failure(ref_id, text, str(exc))

    def retry_pending_notifications(self, repository: Repository) -> None:
        """Re-attempt every notification that failed to send on a
        previous poll cycle (see _deliver()). Called once per poll
        cycle from main.py's _poll_cycle - the matching retry path for
        the Telegram-send step specifically, mirroring SyncEngine.
        retry_pending_failures() for the Didar-sync step. Unlike a
        Didar-sync failure, a Telegram-send failure was never retried
        by anything else: mark_synced()/mark_deal_notified() already
        ran before the send was even attempted (see notify_new_order()/
        notify_new_deal()), so without this queue a failed send had no
        path back to the user at all.

        Retried for 24 hours, however many attempts that takes (a limit of 5
        attempts used to drop messages after a few minutes of outage). A row
        for everybody that fails ends the cycle. A row for one recipient that
        fails only skips that recipient until the next cycle."""
        if not self.is_configured():
            return
        if settings.dry_run:
            # DRY_RUN: don't drain the real retry queue with real sends
            # either - see _deliver()'s dry-run branch above.
            return
        unreachable: set[str] = set()
        for failure in repository.get_pending_notification_failures():
            _, mark, target = failure.ref_id.rpartition(_CHAT_MARK)
            chat_ids = None
            if mark:
                if target in unreachable:
                    continue
                chat_ids = [c for c in self._chat_ids if str(c) == target]
                if not chat_ids:  # no longer a configured recipient
                    repository.clear_notification_failure(failure.ref_id)
                    continue
            try:
                if chat_ids is None:
                    failed = self._send(failure.message_text) or []
                    self._queue_failed_recipients(
                        repository, failure.ref_id, failure.message_text, failed
                    )
                else:
                    self._send(failure.message_text, chat_ids=chat_ids)
                repository.clear_notification_failure(failure.ref_id)
                log.info(
                    "telegram: retry succeeded for queued notification %s", failure.ref_id
                )
            except Exception as exc:
                log.error(
                    "telegram: retry failed for queued notification %s: %s",
                    failure.ref_id, exc,
                )
                repository.record_notification_failure(
                    failure.ref_id, failure.message_text, str(exc)
                )
                if not mark:
                    break  # nobody reachable: stop until the next cycle
                unreachable.add(target)

    # ------------------------------------------------------------------
    # Operational alerts (source outages - see src/source_alerts.py)
    # ------------------------------------------------------------------
    def send_alert(self, text: str) -> bool:
        """Best-effort plain-text alert to every configured recipient.
        Returns True only if it was actually delivered to at least one
        chat, so the caller can retry on the next cycle otherwise."""
        bale_outbox.mirror(
            self.outbox_repository, bale_outbox.alert_ref(text), lambda: text
        )
        try:
            if not self.is_configured():
                return False
            self._send(text)
            return True
        except Exception:
            log.exception("telegram: failed to send operational alert")
            return False

    # ------------------------------------------------------------------
    # Low-level sender
    # ------------------------------------------------------------------
    def _send(self, text: str, chat_ids: Optional[list] = None) -> list[tuple]:
        """Send a message, plain text (no Markdown parse mode), to every
        configured recipient in self._chat_ids (or only to `chat_ids`) - every report/message
        format here is an exact literal template, so parsing/escaping
        Markdown would only risk corrupting it.

        Fan-out semantics: each recipient is sent to independently, so one
        bad chat id (bot blocked/kicked, chat deleted, etc.) never stops
        the message from reaching the others - that failure is logged
        here and skipped. Only if EVERY recipient fails does this method
        re-raise (the last error), so a total outage still surfaces via
        the caller's existing TelegramError handling (logged with the
        order/report context - see notify_new_order() etc.) exactly like
        before there was more than one recipient.

        Returns (chat_id, error) for each recipient that failed while
        others succeeded, so the caller can queue those for retry.

        Every chunk goes out via _post_message() - a plain synchronous
        HTTPS POST (see module docstring). No event loop involved, so
        there is nothing here that can go stale across a thread-pool
        hand-off the way the old async-client-on-a-persistent-loop
        approach did.
        """
        # Telegram caps a single text message at 4096 chars; the reports
        # are well under that, but split defensively if anything ever
        # grows. Splitting on blank lines keeps sections together.
        if len(text) <= 4000:
            chunks = [text]
        else:
            chunks = []
            current = ""
            for paragraph in text.split("\n\n"):
                if len(current) + len(paragraph) + 2 > 4000 and current:
                    chunks.append(current)
                    current = paragraph
                else:
                    current = (current + "\n\n" + paragraph).strip() if current else paragraph
            if current:
                chunks.append(current)

        any_success = False
        last_exc: Optional[BaseException] = None
        failed: list[tuple] = []
        for chat_id in (self._chat_ids if chat_ids is None else chat_ids):
            try:
                for chunk in chunks:
                    self._post_message(chat_id, chunk)
                any_success = True
            except TelegramError as exc:
                last_exc = exc
                failed.append((chat_id, str(exc)))
                log.error("telegram: failed to send to chat_id=%r: %s", chat_id, exc)
            except Exception as exc:  # pragma: no cover - defensive
                last_exc = exc
                failed.append((chat_id, str(exc)))
                log.exception("telegram: unexpected error sending to chat_id=%r", chat_id)

        if not any_success and last_exc is not None:
            raise last_exc
        return failed

    @staticmethod
    def _queue_failed_recipients(
        repository: Repository, ref_id: str, text: str, failed: list
    ) -> None:
        """One retry row per recipient that missed the message, so a retry
        never sends it again to those who already have it."""
        for chat_id, error in failed:
            repository.record_notification_failure(
                f"{ref_id}{_CHAT_MARK}{chat_id}", text, error
            )

    @default_retry()
    def _post(self, client: httpx.Client, method: str, **json_body) -> dict:
        """The actual HTTPS POST, decorated with the same
        exponential-backoff retry every other external API client in
        this project uses (src/http_utils.default_retry) for transient
        5xx/network errors - a 4xx (bad token, blocked chat, etc.) is
        never retried, matching is_retryable_http_error()'s policy.
        Deliberately left raising httpx's own exceptions (not
        TelegramError) so @default_retry()'s predicate - which checks
        for httpx.HTTPStatusError/TransportError specifically - can see
        them; _request() below converts whatever survives all retries
        into TelegramError for the rest of this module."""
        resp = client.post(f"/{method}", json=json_body or None)
        raise_for_status_with_body(resp)
        return resp.json()

    def _request(self, client: httpx.Client, method: str, **json_body) -> dict:
        """One call to `https://api.telegram.org/bot<token>/<method>` -
        no asyncio, no event loop, so nothing here can ever raise
        `RuntimeError('Event loop is closed')` regardless of which OS
        thread APScheduler's ThreadPoolExecutor happens to run this
        poll cycle on (see module docstring for why that was the real
        root cause)."""
        try:
            payload = self._post(client, method, **json_body)
        except httpx.HTTPStatusError as exc:
            raise TelegramError(str(exc)) from exc
        except httpx.TransportError as exc:
            raise TelegramError(f"network error calling {method}: {exc}") from exc
        except ValueError as exc:
            raise TelegramError(f"{method}: non-JSON response") from exc
        if not payload.get("ok", False):
            raise TelegramError(f"{method} failed: {payload!r}")
        return payload

    def _post_message(self, chat_id: Union[int, str], text: str) -> None:
        """sendMessage for one chat_id/chunk - see _request()."""
        assert self._client is not None  # only called after is_configured()
        self._request(self._client, "sendMessage", chat_id=chat_id, text=text)