"""Manual "send the customer SMS now" flow, driven from the Telegram bot.

Why: the phone's address changes (DHCP) and the phone is not always on, so
instead of firing a message 5 hours after every order, orders are only SAVED
(customer_sms_queue, status 'pending') and an operator sends the whole
saved queue with ONE button:

  1. An operator (CUSTOMER_SMS_OPERATOR_CHAT_IDS - only they see the
     button) presses "📨 ارسال پیامک مشتریان".
  2. The bot shows a PREVIEW (count, time estimate, first orders, warnings)
     and the operator confirms. Then, by CUSTOMER_SMS_ROUTE_MODE:
       cloud (default when Cloud creds exist) - no IP question at all;
       local - the fixed SMS_GATEWAY_URL (DHCP-reserved phone), Cloud fallback;
       ask   - the public-relations account (CUSTOMER_SMS_IP_CHAT_ID) is
               asked for the phone's IP (typed - private LAN addresses only -
               or "same IP as before" / "Cloud only").
     Orders older than CUSTOMER_SMS_MAX_AGE_HOURS are skipped, and a batch
     never runs inside the quiet hours (21-09 Tehran) unless the operator
     confirmed that explicitly.
  3. The queue is frozen as a batch (orders arriving later wait for the NEXT
     press). Messages go out in registration order, ONE per
     CUSTOMER_SMS_BATCH_INTERVAL_SECONDS (default 60): local route first,
     the Cloud route if the phone isn't reachable on that IP. Every message
     is re-checked against its marketplace first (cancelled orders are
     skipped) and its final state is confirmed through the gateway's status
     API before the next one is sent.
  4. If a message cannot be sent (both routes fail, the phone reports a
     failure, or it doesn't send within CUSTOMER_SMS_BATCH_STALL_MINUTES)
     the batch STOPS; the rest stay queued for the next press.
  5. A success/failure report goes to every operator and the IP account.

State lives in the report_progress key-value table (survives restarts):
  sms_batch_state  - JSON of the current batch
  sms_gateway_ip   - last IP given ("ip:port")
  sms_menu_v3:<id> - the new bottom menu was already pushed to that chat
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import uuid
from math import ceil
from datetime import datetime, timedelta, timezone
from typing import Callable

from src.customer_sms import (
    MESSAGE_TEXT, CustomerSmsError, CustomerSmsNotifier, build_message, clean_full_name, display_phone,
    first_name_of, normalize_iran_mobile,
)
from src.db.repository import Repository
from src.logger import get_logger

log = get_logger(__name__)

BUTTON_SMS1 = "1️⃣ پیامک اول"
BUTTON_SMS2 = "2️⃣ پیامک دوم"
BUTTON_SEND2 = "📨 ارسال پیامک دوم"
BUTTON_NAMES = "✅ تأیید اسم‌ها"
BUTTON_DEMO1 = "🎬 دموی پیامک اول"
BUTTON_DEMO2 = "🎬 دموی پیامک دوم"
BUTTON_BACK_PANEL = "🔙 پنل پیامکی"
BUTTON_TEXT = "📨 ارسال پیامک اول"
BUTTON_PANEL = "📱 پنل پیامکی"
BUTTON_TEST = "🧪 ارسال تست"
BUTTON_CLEAR = "🗑 خالی کردن صف"
BUTTON_EDIT = "✏️ بررسی و ویرایش گیرنده‌ها"
BUTTON_BACK = "🔙 بازگشت به منوی اصلی"
BUTTON_STATUS = "📊 وضعیت صف پیامک"
BUTTON_RETRY = "🔁 ارسال مجدد تأییدنشده‌ها"
# Labels used by earlier versions of the keyboard: an operator's Telegram may
# still show one until it is refreshed, so presses are mapped to the new ones.
_LEGACY_BUTTONS = {
    "📨 ارسال ۱": BUTTON_TEXT, "📨 ارسال ۲": BUTTON_SEND2, "✅ اسم‌ها": BUTTON_NAMES, "✏️ ویرایش": BUTTON_EDIT,
    "🎬 دمو ۱": BUTTON_DEMO1, "🎬 دمو ۲": BUTTON_DEMO2, "🧪 تست": BUTTON_TEST, "🗑 خالی‌کردن صف": BUTTON_CLEAR,
    "📊 وضعیت صف": BUTTON_STATUS, "🔁 ارسال مجدد": BUTTON_RETRY, "🔙 بازگشت به پنل پیامکی": BUTTON_BACK_PANEL,
    "✏️ ویرایش گیرنده‌ها": BUTTON_EDIT, "🎬 دموی پیامک ۱": BUTTON_DEMO1, "🎬 دموی پیامک ۲": BUTTON_DEMO2,
    "📨 ارسال پیامک ۱": BUTTON_TEXT, "📨 ارسال پیامک ۲": BUTTON_SEND2, "🔙 منوی اصلی": BUTTON_BACK,
}
CALLBACK_PREFIX = "sms:"

_EDIT_KEY = "sms_edit:"
_EDIT_PAGE = 8
_NAMES_PAGE = 6
_DEMO_KEY = "sms_demo:"
_DEMO_WAIT = timedelta(minutes=30)
_EDIT_WAIT = timedelta(minutes=30)
_STATE_KEY = "sms_batch_state"
_IP_KEY = "sms_gateway_ip"
_MENU_KEY = "sms_menu_v3:"
_IP_WAIT = timedelta(minutes=60)  # how long to wait for the IP answer

_IP_RE = re.compile(
    r"^(?:https?://)?(\d{1,3}(?:\.\d{1,3}){3})(?::(\d{2,5}))?/?$"
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip())
    except ValueError:
        return default


def _ids(name: str) -> list[int]:
    out: list[int] = []
    for part in os.getenv(name, "").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.append(int(part))
    return out


def parse_ip_checked(text: str) -> tuple[str | None, str | None]:
    """(ip:port, None) when valid, else (None, "invalid" | "not_private").

    Only PRIVATE LAN addresses are accepted (10.x, 172.16-31.x, 192.168.x):
    the gateway login is sent to whatever address is typed here, so a typo or
    a forged message must never be able to point it at a public host."""
    text = (text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    m = _IP_RE.match(text)
    if not m:
        return None, "invalid"
    ip, port = m.group(1), m.group(2)
    if any(int(o) > 255 for o in ip.split(".")):
        return None, "invalid"
    if port is None:
        port = str(_default_port())
    if not 0 < int(port) < 65536:
        return None, "invalid"
    addr = ipaddress.ip_address(ip)
    if (
        not addr.is_private
        or addr.is_loopback
        or addr.is_unspecified
        or addr.is_link_local
        or addr.is_multicast
    ):
        return None, "not_private"
    return f"{ip}:{port}", None


def parse_ip(text: str) -> str | None:
    """"192.168.1.43", "192.168.1.43:8080" or "http://192.168.1.43:8080" ->
    "192.168.1.43:8080" (default port from SMS_GATEWAY_URL, else 8080).
    None if it isn't a valid PRIVATE IPv4 address."""
    return parse_ip_checked(text)[0]


_IPISH_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){2,}")


def _default_port() -> int:
    m = re.search(r":(\d{2,5})(?:/|$)", os.getenv("SMS_GATEWAY_URL", ""))
    return int(m.group(1)) if m else 8080


class SmsBatchController:
    def __init__(
        self,
        notifier: CustomerSmsNotifier,
        telegram,  # src.telegram.TelegramNotifier (the one that polls updates)
        status_check: Callable[[str, str], str | None] | None = None,
    ) -> None:
        self._sms = notifier
        self._tg = telegram
        self._status_check = status_check
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Who is who
    # ------------------------------------------------------------------
    @staticmethod
    def operators() -> list[int]:
        return _ids("CUSTOMER_SMS_OPERATOR_CHAT_IDS")

    @staticmethod
    def ip_chat() -> int | None:
        ids = _ids("CUSTOMER_SMS_IP_CHAT_ID")
        return ids[0] if ids else None

    def is_operator(self, chat_id) -> bool:
        return chat_id in self.operators()

    def _everyone(self) -> list[int]:
        out = list(self.operators())
        ip = self.ip_chat()
        if ip is not None and ip not in out:
            out.append(ip)
        return out

    def keyboard_rows(self, chat_id) -> list[list[dict]]:
        """Extra main-menu rows: ONE "SMS panel" button, operators only. It
        opens the sub-menu below (panel_keyboard)."""
        if self.is_operator(chat_id) and self._sms.mode() == "manual":
            return [[{"text": BUTTON_PANEL}]]
        return []

    @staticmethod
    def panel_keyboard() -> dict:
        """The SMS panel's first screen: one entry per message (پیامک اول /
        پیامک دوم) + a way back to the main menu."""
        return {
            "keyboard": [
                [{"text": BUTTON_SMS1}, {"text": BUTTON_SMS2}],
                [{"text": BUTTON_BACK}],
            ],
            "resize_keyboard": True,
        }

    @staticmethod
    def sms1_keyboard() -> dict:
        """پیامک اول (order registered): long labels two per row, short ones
        three per row (client request 2026-12-08)."""
        return {
            "keyboard": [
                [{"text": BUTTON_TEXT}, {"text": BUTTON_DEMO1}],
                [{"text": BUTTON_NAMES}, {"text": BUTTON_EDIT}],
                [{"text": BUTTON_STATUS}, {"text": BUTTON_RETRY}],
                [{"text": BUTTON_TEST}, {"text": BUTTON_CLEAR}, {"text": BUTTON_BACK_PANEL}],
            ],
            "resize_keyboard": True,
        }

    @staticmethod
    def sms2_keyboard() -> dict:
        """پیامک دوم: only the (not yet active) send button for now."""
        return {
            "keyboard": [
                [{"text": BUTTON_SEND2}],
                [{"text": BUTTON_DEMO2}],
                [{"text": BUTTON_BACK_PANEL}],
            ],
            "resize_keyboard": True,
        }

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def route_mode(self) -> str:
        """"cloud" | "local" | "ask" (see module docstring). Unset: Cloud
        when its credentials exist, else ask for the IP. A choice whose
        credentials are missing falls back to "ask"."""
        raw = os.getenv("CUSTOMER_SMS_ROUTE_MODE", "").strip().lower()
        cloud_ok = self._sms._cloud_route() is not None
        local_ok = self._sms._local_route() is not None
        if raw == "local":
            return "local" if local_ok else "ask"
        if raw == "ask":
            return "ask"
        if raw in ("", "cloud"):
            return "cloud" if cloud_ok else "ask"
        return "ask"

    @staticmethod
    def _ttl_seconds() -> int | None:
        """Gateway-side expiry of each message: by default the stall time, so
        a phone that is offline/stopped can never deliver it later (0 = off)."""
        minutes = _env_int(
            "CUSTOMER_SMS_TTL_MINUTES", _env_int("CUSTOMER_SMS_BATCH_STALL_MINUTES", 10)
        )
        return minutes * 60 if minutes > 0 else None

    @staticmethod
    def _confirm_enabled() -> bool:
        return os.getenv("CUSTOMER_SMS_CONFIRM", "true").strip().lower() != "false"

    @staticmethod
    def _max_age_hours() -> int:
        return max(0, _env_int("CUSTOMER_SMS_MAX_AGE_HOURS", 72))

    def _stale_cutoff(self, now: datetime) -> datetime | None:
        h = self._max_age_hours()
        return now - timedelta(hours=h) if h else None

    def _stale_count(self, repo: Repository, now: datetime, exclude_review: bool = False) -> int:
        cutoff = self._stale_cutoff(now)
        return repo.count_stale_pending_customer_sms(cutoff, exclude_review) if cutoff else 0

    def _skip_stale(self, repo: Repository, now: datetime) -> int:
        cutoff = self._stale_cutoff(now)
        if not cutoff:
            return 0
        return repo.skip_stale_pending_customer_sms(
            cutoff, f"سفارش قدیمی‌تر از {self._max_age_hours()} ساعت؛ ارسال نشد"
        )

    def _in_quiet_hours(self, now: datetime) -> bool:
        return self._sms._apply_quiet_hours(now) != now

    @staticmethod
    def _quiet_label() -> str:
        return f"{_env_int('CUSTOMER_SMS_QUIET_START', 21):02d}:00 تا {_env_int('CUSTOMER_SMS_QUIET_END', 9):02d}:00"

    # ------------------------------------------------------------------
    # Telegram helpers (best effort, never raise)
    # ------------------------------------------------------------------
    def _say(self, chat_id, text: str, keyboard: dict | None = None) -> None:
        try:
            if keyboard is None:
                self._tg._send_plain_message(chat_id, text)
            else:
                self._tg._send_message_with_keyboard(chat_id, text, keyboard)
        except Exception:
            log.exception("sms_batch: could not message chat %s", chat_id)

    def _say_all(self, text: str) -> None:
        for chat_id in self._everyone():
            self._say(chat_id, text)

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------
    @staticmethod
    def _load(repo: Repository) -> dict | None:
        raw = repo.get_report_marker(_STATE_KEY)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    @staticmethod
    def _save(repo: Repository, state: dict | None) -> None:
        repo.set_report_marker(_STATE_KEY, json.dumps(state) if state else "")

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    # Menu
    # ------------------------------------------------------------------
    def ensure_menu(self, repo: Repository) -> None:
        """Push the bottom menu with the buttons once to each operator
        (Telegram keeps showing the old keyboard until it is replaced)."""
        if self._sms.mode() != "manual":
            return
        for chat_id in self.operators():
            key = f"{_MENU_KEY}{chat_id}"
            if repo.get_report_marker(key):
                continue
            kb = self._tg._reply_keyboard_for(chat_id)
            self._say(
                chat_id,
                "✅ منوی بات به‌روز شد: دکمهٔ «📱 پنل پیامکی» اضافه شد؛ ارسال پیامک، "
                "وضعیت صف و ارسال مجدد تأییدنشده‌ها داخل آن است.",
                kb,
            )
            repo.set_report_marker(key, "1")

    # ------------------------------------------------------------------
    # Incoming Telegram events
    # ------------------------------------------------------------------
    def handle_message(self, chat_id, text: str, repo: Repository) -> bool:
        """True if the message was consumed (a button press or an IP answer)."""
        if not self.is_operator(chat_id) and chat_id != self.ip_chat():
            return False
        text = _LEGACY_BUTTONS.get(text, text)
        with self._lock:
            if text in (BUTTON_PANEL, BUTTON_BACK, BUTTON_EDIT, BUTTON_TEXT, BUTTON_STATUS, BUTTON_RETRY, BUTTON_TEST,
                        BUTTON_CLEAR, BUTTON_SMS1, BUTTON_SMS2, BUTTON_SEND2, BUTTON_NAMES, BUTTON_BACK_PANEL,
                        BUTTON_DEMO1, BUTTON_DEMO2):
                if not self.is_operator(chat_id):
                    return False
                if text in (BUTTON_PANEL, BUTTON_BACK_PANEL):
                    self._say(chat_id, "📱 پنل پیامکی مشتریان:\nپیامک اول یا پیامک دوم را انتخاب کنید.", self.panel_keyboard())
                elif text == BUTTON_SMS1:
                    review = repo.count_review_customer_sms()
                    note = f"\n⏸ {review} اسم منتظر تأیید است (دکمهٔ «{BUTTON_NAMES}»)." if review else ""
                    hint = (
                        f"\n\n«{BUTTON_NAMES}»: فقط اسم‌های انگلیسی که خودمان فارسی کرده‌ایم و باید روابط عمومی "
                        "تأیید یا اصلاح کند.\n"
                        f"«{BUTTON_EDIT}»: همهٔ سفارش‌های داخل صف؛ هر اسم یا شماره‌ای را می‌توانید قبل از ارسال عوض کنید."
                    )
                    self._say(chat_id, "1️⃣ پیامک اول (ثبت سفارش):" + note + hint, self.sms1_keyboard())
                elif text == BUTTON_SMS2:
                    self._say(chat_id, "2️⃣ پیامک دوم:", self.sms2_keyboard())
                elif text == BUTTON_SEND2:
                    self._say(
                        chat_id,
                        "ℹ️ متن و زمان ارسال پیامک دوم هنوز تعریف نشده؛ این دکمه بعد از مشخص شدن متن فعال می‌شود. "
                        "فعلاً چیزی ارسال نمی‌شود.",
                    )
                elif text == BUTTON_NAMES:
                    self._names_list(chat_id, repo, 0)
                elif text in (BUTTON_DEMO1, BUTTON_DEMO2):
                    self._demo_start(chat_id, repo, 1 if text == BUTTON_DEMO1 else 2)
                elif text == BUTTON_BACK:
                    self._say(chat_id, "منوی اصلی:", self._tg._reply_keyboard_for(chat_id))
                elif text == BUTTON_EDIT:
                    self._edit_list(chat_id, repo, 0)
                elif text == BUTTON_TEXT:
                    self._request(chat_id, repo)
                elif text == BUTTON_STATUS:
                    self._status(chat_id, repo)
                elif text == BUTTON_TEST:
                    self._test_send(chat_id, repo)
                elif text == BUTTON_CLEAR:
                    self._clear_request(chat_id, repo)
                else:
                    self._retry_request(chat_id, repo)
                if text not in (BUTTON_EDIT, BUTTON_NAMES):
                    repo.set_report_marker(f"{_EDIT_KEY}{chat_id}", "")  # leaving edit mode
                if text not in (BUTTON_DEMO1, BUTTON_DEMO2):
                    repo.set_report_marker(f"{_DEMO_KEY}{chat_id}", "")  # leaving demo mode
                return True
            if self.is_operator(chat_id) and self._demo_answer(chat_id, text, repo):
                return True
            if self.is_operator(chat_id) and self._edit_answer(chat_id, text, repo):
                return True
            state = self._load(repo)
            if state and state.get("state") == "awaiting_ip":
                ip, problem = parse_ip_checked(text)
                if ip:
                    self._start(repo, ip, bool(state.get("override_quiet")))
                    return True
                if problem == "not_private" or _IPISH_RE.search(
                    (text or "").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
                ):
                    self._say(
                        chat_id,
                        "⚠️ این آی‌پی قابل قبول نیست. فقط آی‌پی شبکهٔ داخلی گوشی پذیرفته می‌شود "
                        "(مثل 192.168.1.43، 10.x.x.x یا 172.16–31.x.x).",
                    )
                    return True
            return False

    def handle_callback(self, chat_id, data: str, repo: Repository) -> bool:
        if not data.startswith(CALLBACK_PREFIX):
            return False
        if not self.is_operator(chat_id) and chat_id != self.ip_chat():
            return True  # swallow: not allowed
        action = data[len(CALLBACK_PREFIX):]
        with self._lock:
            if action.startswith(("ep:", "ee:")) or action == "ex":
                if self.is_operator(chat_id):
                    self._edit_callback(chat_id, action, repo)
                return True
            if action == "dx" or action.startswith("demotest:"):
                if self.is_operator(chat_id):
                    self._demo_callback(chat_id, action, repo)
                return True
            if action.startswith(("np:", "nok:", "nall:")):
                if self.is_operator(chat_id):
                    self._names_callback(chat_id, action, repo)
                return True
            if action in ("retry", "retrycancel"):
                if self.is_operator(chat_id):
                    self._retry_answer(chat_id, repo, action == "retry")
                return True
            if action in ("clear", "clearcancel"):
                if self.is_operator(chat_id):
                    self._clear_answer(chat_id, repo, action == "clear")
                return True
            state = self._load(repo)
            if not state or state.get("state") not in ("awaiting_confirm", "awaiting_ip"):
                self._say(chat_id, "این درخواست دیگر معتبر نیست. دوباره دکمه را بزنید.")
                return True
            if action == "cancel":
                self._save(repo, None)
                self._say_all("❌ ارسال پیامک‌ها لغو شد. پیام‌ها در صف می‌مانند.")
            elif action == "go":
                if state["state"] == "awaiting_confirm" and self.is_operator(chat_id):
                    self._after_confirm(chat_id, repo, state)
            elif action in ("same", "cloud") and state["state"] == "awaiting_ip":
                override = bool(state.get("override_quiet"))
                if action == "cloud":
                    self._start(repo, "", override)
                else:
                    prev = repo.get_report_marker(_IP_KEY)
                    if not prev:
                        m = re.search(r"//([^/:]+(?::\d+)?)", os.getenv("SMS_GATEWAY_URL", ""))
                        prev = parse_ip(m.group(1)) if m else None
                    if not prev:
                        self._say(chat_id, "آی‌پی قبلی ثبت نشده. آی‌پی را بنویسید یا «فقط Cloud» را بزنید.")
                        return True
                    self._start(repo, prev, override)
        return True

    # ------------------------------------------------------------------
    # Flow
    # ------------------------------------------------------------------
    def _request(self, chat_id, repo: Repository) -> None:
        state = self._load(repo)
        if state and state.get("state") == "running":
            done = len(state.get("handed", []))
            self._say(chat_id, f"⏳ ارسال در حال انجام است ({done} از {state['total']}).")
            return
        if state and state.get("state") == "awaiting_ip":
            self._send_ip_prompt(repo, state)
            self._say(chat_id, "منتظر آی‌پی از روابط عمومی هستیم؛ درخواست دوباره ارسال شد.")
            return
        if state and state.get("state") == "awaiting_confirm":
            self._send_preview(chat_id, repo, state)
            return
        if not self._sms.is_enabled():
            self._say(chat_id, "⚠️ ارسال پیامک مشتری غیرفعال است (CUSTOMER_SMS_ENABLED یا تنظیمات گیت‌وی).")
            return
        from src.customer_sms import settings as _settings
        if _settings.dry_run or os.getenv("CUSTOMER_SMS_DRY_RUN", "false").strip().lower() == "true":
            self._say(chat_id, "⚠️ حالت آزمایشی (DRY_RUN) روشن است؛ چیزی ارسال نمی‌شود.")
            return
        self._release_names(repo)
        pending_all = repo.count_pending_customer_sms()
        if pending_all == 0:
            self._say(chat_id, "📭 صف خالی است؛ پیامکی برای ارسال نیست.")
            return
        review = repo.count_review_customer_sms()
        pending = pending_all - review          # names awaiting approval are held back
        if pending == 0:
            self._say(
                chat_id,
                f"⏸ همهٔ {review} پیام صف منتظر تأیید اسم هستند. اول «{BUTTON_NAMES}» را بزنید.",
            )
            return
        now = self._now()
        stale = self._stale_count(repo, now, exclude_review=True)
        if pending - stale <= 0:
            skipped = self._skip_stale(repo, now)
            self._say(
                chat_id,
                f"📭 همهٔ {skipped} پیام صف قدیمی‌تر از {self._max_age_hours()} ساعت بودند و رد شدند؛ "
                "چیزی برای ارسال نیست.",
            )
            return
        mode = self.route_mode()
        if mode == "ask" and self.ip_chat() is None:
            self._say(chat_id, "⚠️ CUSTOMER_SMS_IP_CHAT_ID در تنظیمات مشخص نشده.")
            return
        quiet = self._in_quiet_hours(now)
        new_state: dict = {
            "state": "awaiting_confirm",
            "requested_by": chat_id,
            "requested_at": now.isoformat(),
            "pending": pending - stale,
            "stale": stale,
            "review": review,
            "override_quiet": False,
        }
        if self._confirm_enabled() or quiet:
            self._save(repo, new_state)
            self._send_preview(chat_id, repo, new_state)
        else:
            self._after_confirm(chat_id, repo, new_state)

    def _send_preview(self, chat_id, repo: Repository, state: dict) -> None:
        n = state["pending"]
        interval = _env_int("CUSTOMER_SMS_BATCH_INTERVAL_SECONDS", 60)
        minutes = max(1, ceil(n * interval / 60))
        lines = [
            f"📨 آمادهٔ ارسال: {n} پیامک",
            f"⏱ زمان تقریبی: حدود {minutes} دقیقه (هر {interval} ثانیه یکی)",
        ]
        sample = repo.peek_pending_customer_sms(3)
        if sample:
            lines.append("\nنمونه (اولین‌ها):")
            for platform, order_id, phone in sample:
                phone = str(phone)
                masked = f"{phone[:4]}***{phone[-3:]}" if len(phone) >= 8 else phone
                lines.append(f"• {platform} {order_id} — {masked}")
        review_now = repo.count_review_customer_sms()
        if review_now:
            lines.append(
                f"\n⏸ {review_now} پیام چون اسمشان هنوز تأیید نشده در این دسته نمی‌رود "
                f"(دکمهٔ «{BUTTON_NAMES}»)."
            )
        if state.get("stale"):
            lines.append(
                f"\n⏭ {state['stale']} پیام قدیمی‌تر از {self._max_age_hours()} ساعت است و ارسال نمی‌شود."
            )
        quiet = self._in_quiet_hours(self._now())
        if quiet:
            lines.append(
                f"\n🌙 الان داخل ساعت سکوت ({self._quiet_label()}) است؛ مشتری‌ها شب پیامک می‌گیرند. "
                "فقط اگر واقعاً لازم است ادامه دهید."
            )
        lines.append("\n(سفارش‌های لغو، ارسال‌شده یا تحویل‌شده هنگام ارسال خودکار رد می‌شوند.)")
        go = "⚠️ با این حال شروع کن" if quiet else "✅ شروع ارسال"
        kb = {"inline_keyboard": [
            [{"text": "✏️ بررسی و ویرایش گیرنده‌ها", "callback_data": f"{CALLBACK_PREFIX}ep:0"}],
        ] + ([[{"text": f"✅ تأیید اسم‌ها ({review_now})", "callback_data": f"{CALLBACK_PREFIX}np:0"}]] if review_now else []) + [
            [{"text": go, "callback_data": f"{CALLBACK_PREFIX}go"}],
            [{"text": "❌ لغو", "callback_data": f"{CALLBACK_PREFIX}cancel"}],
        ]}
        self._say(chat_id, "\n".join(lines), kb)

    def _after_confirm(self, chat_id, repo: Repository, state: dict) -> None:
        now = self._now()
        override = self._in_quiet_hours(now)  # confirmed knowingly (see preview)
        mode = self.route_mode()
        if mode == "ask":
            state = dict(
                state, state="awaiting_ip", requested_at=now.isoformat(), override_quiet=override
            )
            self._save(repo, state)
            self._send_ip_prompt(repo, state)
            if chat_id != self.ip_chat():
                self._say(
                    chat_id,
                    f"📨 درخواست ارسال {state['pending']} پیامک برای روابط عمومی فرستاده شد؛ "
                    "منتظر آی‌پی گوشی هستیم.",
                )
            return
        # cloud: no local route at all ("" ); local: the fixed .env address (None)
        self._start(repo, "" if mode == "cloud" else None, override)

    def _send_ip_prompt(self, repo: Repository, state: dict) -> None:
        prev = repo.get_report_marker(_IP_KEY)
        rows = []
        if prev:
            rows.append([(f"✅ همان آی‌پی قبلی ({prev})", f"{CALLBACK_PREFIX}same")])
        rows.append([("☁️ فقط Cloud (بدون آی‌پی)", f"{CALLBACK_PREFIX}cloud")])
        rows.append([("❌ لغو", f"{CALLBACK_PREFIX}cancel")])
        kb = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}
        self._say(
            self.ip_chat(),
            f"📨 {state['pending']} پیامک مشتری آمادهٔ ارسال است.\n\n"
            "۱) لطفاً اپ SMS Gateway را روی گوشی استارت کنید (دکمهٔ START).\n"
            "۲) آی‌پی Local Address گوشی را همین‌جا بفرستید، مثلاً 192.168.1.43\n"
            + (f"\nاگر عوض نشده، دکمهٔ «همان آی‌پی قبلی» ({prev}) را بزنید." if prev else ""),
            kb,
        )

    def _start(self, repo: Repository, ip: str | None, override_quiet: bool = False) -> None:
        """ip: "host:port" = Local route at that address; "" = Cloud only;
        None = Local at the fixed SMS_GATEWAY_URL from .env."""
        now = self._now()
        stale = self._skip_stale(repo, now)
        batch_id = uuid.uuid4().hex[:12]
        total = repo.claim_pending_customer_sms(batch_id)
        if total == 0:
            self._save(repo, None)
            self._say_all("📭 پیامی برای ارسال نمانده بود (همه قدیمی یا رد شده بودند).")
            return
        if ip:
            repo.set_report_marker(_IP_KEY, ip)
        state: dict = {
            "state": "running",
            "batch_id": batch_id,
            "ip": ip,
            "total": total,
            "stale": stale,
            "override_quiet": override_quiet,
            "handed": [],       # [platform, order_id] handed to the phone
            "skipped": [],      # [platform, order_id, reason]
            "routes": {"local": 0, "cloud": 0},
            "started_at": now.isoformat(),
            "last_send_at": None,
            "status_check_fails": 0,  # consecutive network/API errors re-checking order status
        }
        self._save(repo, state)
        self._apply_route(state)
        self._sms._local_down_until = None  # try the local route first
        interval = _env_int("CUSTOMER_SMS_BATCH_INTERVAL_SECONDS", 60)
        if ip:
            route = f"مسیر: اول Local ({ip})، در صورت نشدن Cloud."
        elif ip == "":
            route = "مسیر: فقط Cloud."
        else:
            route = "مسیر: اول Local (آدرس ثابت تنظیم‌شده)، در صورت نشدن Cloud."
        text = (
            f"🚀 شروع ارسال {total} پیامک (هر {interval} ثانیه یکی، به ترتیب ثبت سفارش).\n{route}"
            "\nگوشی باید روشن و آنلاین و اپ SMS Gateway در حال اجرا باشد."
        )
        if stale:
            text += f"\n⏭ {stale} پیام قدیمی رد شد."
        self._say_all(text)

    # ------------------------------------------------------------------
    # Status / retry buttons
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Review / edit recipients (name + phone) before sending
    # ------------------------------------------------------------------
    def _edit_list(self, chat_id, repo: Repository, page: int) -> None:
        total = repo.count_pending_customer_sms()
        if total == 0:
            self._say(chat_id, "📭 صف خالی است؛ گیرنده‌ای برای بررسی نیست.")
            return
        pages = max(1, ceil(total / _EDIT_PAGE))
        page = min(max(page, 0), pages - 1)
        rows = repo.list_pending_customer_sms_recipients(page * _EDIT_PAGE, _EDIT_PAGE)
        lines = [f"📋 گیرندگان صف ({total} نفر) - صفحه {page + 1} از {pages}",
                 "همهٔ سفارش‌های صف (نه فقط اسم‌های انگلیسی). اگر اسم یا شماره‌ای اشتباه است، دکمهٔ ✏️ همان ردیف را بزنید.\n"
                 f"اسم‌های انگلیسی منتظر تأیید از «{BUTTON_NAMES}» بررسی می‌شوند.\n"]
        buttons = []
        for i, (rowid, platform, order_id, phone, name, first) in enumerate(rows, start=page * _EDIT_PAGE + 1):
            shown = name or "— (اسم ثبت نشده)"
            lines.append(f"{i}. {shown}\n    📱 {display_phone(phone)}  ({platform} {order_id})")
            buttons.append([{"text": f"✏️ {i}. {shown[:24]}", "callback_data": f"{CALLBACK_PREFIX}ee:{rowid}"}])
        nav = []
        if page > 0:
            nav.append({"text": "◀️ قبلی", "callback_data": f"{CALLBACK_PREFIX}ep:{page - 1}"})
        if page < pages - 1:
            nav.append({"text": "بعدی ▶️", "callback_data": f"{CALLBACK_PREFIX}ep:{page + 1}"})
        if nav:
            buttons.append(nav)
        self._say(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _edit_callback(self, chat_id, action: str, repo: Repository) -> None:
        if action == "ex":
            repo.set_report_marker(f"{_EDIT_KEY}{chat_id}", "")
            self._say(chat_id, "ویرایش لغو شد.")
            return
        kind, _, arg = action.partition(":")
        if not arg.lstrip("-").isdigit():
            return
        if kind == "ep":
            self._edit_list(chat_id, repo, int(arg))
            return
        row = repo.get_customer_sms_recipient(int(arg))
        if row is None or row[6] != "pending":
            self._say(chat_id, "این پیام دیگر در صف نیست (ارسال یا رد شده)؛ قابل ویرایش نیست.")
            return
        rowid, platform, order_id, phone, name, _first, _status = row
        repo.set_report_marker(
            f"{_EDIT_KEY}{chat_id}",
            json.dumps({"rowid": rowid, "at": self._now().isoformat()}),
        )
        self._say(
            chat_id,
            f"✏️ ویرایش گیرنده ({platform} {order_id})\n"
            f"اسم فعلی: {name or '—'}\nشمارهٔ فعلی: {display_phone(phone)}\n\n"
            "اسم و فامیل جدید یا شمارهٔ جدید را بنویسید و بفرستید.\n"
            "• فقط اسم → اسم عوض می‌شود\n• فقط شماره (مثل 09121234567) → شماره عوض می‌شود\n"
            "• هر دو → در دو خط جدا\n"
            "پیام با اسم کوچک ارسال می‌شود (مثلاً «جواد جان …»).",
            {"inline_keyboard": [[{"text": "❌ انصراف", "callback_data": f"{CALLBACK_PREFIX}ex"}]]},
        )

    def _edit_answer(self, chat_id, text: str, repo: Repository) -> bool:
        """True if `text` was the answer to a pending edit prompt."""
        raw = repo.get_report_marker(f"{_EDIT_KEY}{chat_id}")
        if not raw:
            return False
        try:
            info = json.loads(raw)
            started = datetime.fromisoformat(info["at"])
            rowid = int(info["rowid"])
        except (ValueError, KeyError, TypeError):
            repo.set_report_marker(f"{_EDIT_KEY}{chat_id}", "")
            return False
        text = (text or "").strip()
        if text.startswith("/") or self._now() - started > _EDIT_WAIT:
            repo.set_report_marker(f"{_EDIT_KEY}{chat_id}", "")
            return False
        name = phone = None
        for line in [ln.strip() for ln in text.splitlines() if ln.strip()]:
            digits = line.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
            if sum(ch.isdigit() for ch in digits) >= 7:
                phone = normalize_iran_mobile(digits)
                if phone is None:
                    self._say(chat_id, "⚠️ این شماره معتبر نیست؛ شمارهٔ موبایل ۱۱ رقمی (مثل 09121234567) بفرستید.")
                    return True
            else:
                clean = clean_full_name(line)
                if not clean or any(ch.isdigit() for ch in clean) or len(clean) < 2 or first_name_of(clean) is None:
                    self._say(chat_id, "⚠️ اسم معتبر نیست؛ فقط حروف (مثلاً «جواد رضایی») بفرستید.")
                    return True
                name = clean
        if name is None and phone is None:
            return False
        ok = repo.update_customer_sms_recipient(
            rowid, phone=phone, customer_name=name,
            first_name=first_name_of(name) if name else None,
        )
        repo.set_report_marker(f"{_EDIT_KEY}{chat_id}", "")
        if not ok:
            self._say(chat_id, "این پیام دیگر در صف نیست؛ تغییری اعمال نشد.")
            return True
        if name:
            # An operator typed this name: it counts as approved, and the
            # Latin original -> Persian first name is remembered for next time.
            original = repo.get_customer_sms_name_original(rowid)
            if original:
                repo.remember_name_fix(original, first_name_of(name))
            repo.mark_customer_sms_name_ok(rowid)
        row = repo.get_customer_sms_recipient(rowid)
        self._say(
            chat_id,
            f"✅ ذخیره شد: {row[4] or '—'} — {display_phone(row[3])}",
            {"inline_keyboard": [[{"text": "📋 برگشت به لیست", "callback_data": f"{CALLBACK_PREFIX}ep:0"}]]},
        )
        return True

    # ------------------------------------------------------------------
    # Name approval (names we transliterated from Latin letters)
    # ------------------------------------------------------------------
    def _names_list(self, chat_id, repo: Repository, page: int) -> None:
        self._release_names(repo)
        total = repo.count_review_customer_sms()
        if total == 0:
            self._say(chat_id, "✅ اسمی منتظر تأیید نیست.")
            return
        pages = max(1, ceil(total / _NAMES_PAGE))
        page = min(max(page, 0), pages - 1)
        rows = repo.list_review_customer_sms(page * _NAMES_PAGE, _NAMES_PAGE)
        lines = [
            f"✅ اسم‌های منتظر تأیید ({total} مورد) - صفحه {page + 1} از {pages}",
            "اسمی که مشتری با حروف انگلیسی نوشته و ما به فارسی برگردانده‌ایم. "
            "درست است؟ «✅» را بزنید؛ اشتباه است؟ «✏️» و اسم درست را بفرستید.",
            "اگر تا مهلت تعیین‌شده تأیید نشود، پیام با «دوست جان» ارسال می‌شود. "
            "اسم تأییدشده برای دفعهٔ بعد یادآوری می‌شود.\n",
        ]
        buttons = []
        for i, (rowid, platform, order_id, _phone, name, first, original) in enumerate(rows, start=page * _NAMES_PAGE + 1):
            lines.append(f"{i}. {original or '—'}  ←  {name or '—'}\n    ({platform} {order_id})")
            shown = (first or name or "?")[:14]
            buttons.append([
                {"text": f"✅ {i}. {shown}", "callback_data": f"{CALLBACK_PREFIX}nok:{rowid}"},
                {"text": f"✏️ {i}", "callback_data": f"{CALLBACK_PREFIX}ee:{rowid}"},
            ])
        buttons.append([{"text": "✅ تأیید همهٔ این صفحه", "callback_data": f"{CALLBACK_PREFIX}nall:{page}"}])
        nav = []
        if page > 0:
            nav.append({"text": "◀️ قبلی", "callback_data": f"{CALLBACK_PREFIX}np:{page - 1}"})
        if page < pages - 1:
            nav.append({"text": "بعدی ▶️", "callback_data": f"{CALLBACK_PREFIX}np:{page + 1}"})
        if nav:
            buttons.append(nav)
        self._say(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _names_callback(self, chat_id, action: str, repo: Repository) -> None:
        kind, _, arg = action.partition(":")
        if not arg.lstrip("-").isdigit():
            return
        n = int(arg)
        if kind == "np":
            self._names_list(chat_id, repo, n)
        elif kind == "nok":
            if repo.approve_customer_sms_name(n):
                self._say(chat_id, "✅ اسم تأیید شد.")
            else:
                self._say(chat_id, "این پیام دیگر در صف نیست.")
            self._names_list(chat_id, repo, 0)
        elif kind == "nall":
            done = 0
            for rowid, *_rest in repo.list_review_customer_sms(n * _NAMES_PAGE, _NAMES_PAGE):
                done += 1 if repo.approve_customer_sms_name(rowid) else 0
            self._say(chat_id, f"✅ {done} اسم تأیید شد.")
            self._names_list(chat_id, repo, 0)

    def _status(self, chat_id, repo: Repository) -> None:
        now = self._now()
        by = repo.count_customer_sms_by_status()
        pending = by.get("pending", 0)
        stale = self._stale_count(repo, now)
        lines = ["📊 وضعیت صف پیامک مشتریان"]
        lines.append(f"📥 در صف: {pending}" + (f" (قدیمی و ردشدنی: {stale})" if stale else ""))
        review = repo.count_review_customer_sms()
        if review:
            lines.append(f"⏸ منتظر تأیید اسم: {review}")
        lines.append(f"⏳ تأییدنشده توسط گوشی: {by.get('accepted', 0)}")
        lines.append(f"✅ ارسال‌شده در ۲۴ ساعت اخیر: {repo.count_customer_sms_sent_since(now - timedelta(hours=24))}")
        lines.append(f"❌ ناموفق: {by.get('failed', 0)}")
        lines.append(f"⏭ ردشده: {by.get('skipped', 0)}")
        state = self._load(repo)
        if state:
            if state["state"] == "running":
                lines.append(f"\n🚀 ارسال در حال انجام: {len(state['handed'])} از {state['total']}")
            elif state["state"] == "awaiting_ip":
                lines.append("\n⌛ منتظر آی‌پی گوشی از روابط عمومی")
            elif state["state"] == "awaiting_confirm":
                lines.append("\n⌛ منتظر تأیید شروع ارسال")
        mode = {"cloud": "فقط Cloud", "local": "Local ثابت + Cloud", "ask": "پرسیدن آی‌پی"}[self.route_mode()]
        lines.append(f"\nروش ارسال: {mode}")
        if self._in_quiet_hours(now):
            lines.append(f"🌙 الان ساعت سکوت ({self._quiet_label()}) است.")
        self._say(chat_id, "\n".join(lines))

    def _test_send(self, chat_id, repo: Repository) -> None:
        """One message to the admin's own number (CUSTOMER_SMS_TEST_PHONE),
        outside the queue: checks the whole path without touching customers."""
        from src.customer_sms import normalize_iran_mobile
        from src.customer_sms import settings as _settings
        state = self._load(repo)
        if state and state.get("state") == "running":
            self._say(chat_id, "⏳ ارسال دسته در حال انجام است؛ بعد از پایانش تست کنید.")
            return
        phone = normalize_iran_mobile(os.getenv("CUSTOMER_SMS_TEST_PHONE", ""))
        if not phone:
            self._say(chat_id, "⚠️ CUSTOMER_SMS_TEST_PHONE (شمارهٔ تست) در تنظیمات مشخص نشده.")
            return
        if not self._sms.is_enabled():
            self._say(chat_id, "⚠️ ارسال پیامک مشتری غیرفعال است.")
            return
        if _settings.dry_run or os.getenv("CUSTOMER_SMS_DRY_RUN", "false").strip().lower() == "true":
            self._say(chat_id, "⚠️ حالت آزمایشی (DRY_RUN) روشن است؛ چیزی ارسال نمی‌شود.")
            return
        self._send_one(chat_id, repo, phone, "🧪 پیام آزمایشی سیستم سفارش‌ها (فرازهنر). نیازی به اقدام نیست.", "تست")

    def _send_one(self, chat_id, repo: Repository, phone: str, text: str, label: str) -> bool:
        """Send ONE message outside the queue (test / demo) through the same
        route logic as a batch, and watch the phone's confirmation."""
        mode = self.route_mode()
        ip = repo.get_report_marker(_IP_KEY) if mode == "ask" else None
        route_state = {"ip": "" if mode == "cloud" or (mode == "ask" and not ip) else (ip or None)}
        self._apply_route(route_state)
        self._sms._local_down_until = None
        try:
            route, gid = self._sms._send(phone, text, self._now(), ttl=180)
        except CustomerSmsError as exc:
            self._say(chat_id, f"❌ {label} ارسال نشد: {exc}")
            return False
        finally:
            self._sms.local_url_override = None
            self._sms.local_disabled = False
        self._say(chat_id, f"📤 پیام {label} به گوشی داده شد ({route})؛ منتظر تأیید گوشی هستیم…")
        if gid:
            self._start_watch(chat_id, route, gid)
        return True

    # ------------------------------------------------------------------
    # Demo: the REAL customer text, sent to a number the operator chooses
    # ------------------------------------------------------------------
    def _demo_text(self, kind: int, first_name: str | None) -> str | None:
        """The exact text a customer gets. پیامک دوم has no text yet -> None."""
        return build_message(first_name) if kind == 1 else None

    def _demo_ready(self, chat_id, repo: Repository) -> bool:
        from src.customer_sms import settings as _settings
        state = self._load(repo)
        if state and state.get("state") == "running":
            self._say(chat_id, "⏳ ارسال دسته در حال انجام است؛ بعد از پایانش دمو بفرستید.")
            return False
        if not self._sms.is_enabled():
            self._say(chat_id, "⚠️ ارسال پیامک مشتری غیرفعال است.")
            return False
        if _settings.dry_run or os.getenv("CUSTOMER_SMS_DRY_RUN", "false").strip().lower() == "true":
            self._say(chat_id, "⚠️ حالت آزمایشی (DRY_RUN) روشن است؛ چیزی ارسال نمی‌شود.")
            return False
        return True

    def _demo_start(self, chat_id, repo: Repository, kind: int) -> None:
        if kind == 2 or self._demo_text(kind, None) is None:
            self._say(
                chat_id,
                "🎬 دموی پیامک دوم\nمتن پیامک دوم هنوز تعریف نشده؛ بعد از مشخص شدن متن، "
                "این دکمه با همان روش دموی پیامک اول کار می‌کند. فعلاً چیزی ارسال نمی‌شود.",
            )
            return
        sample = self._demo_text(kind, "جواد")
        test_phone = os.getenv("CUSTOMER_SMS_TEST_PHONE", "").strip()
        repo.set_report_marker(
            f"{_DEMO_KEY}{chat_id}", json.dumps({"kind": kind, "at": self._now().isoformat()})
        )
        rows = []
        if test_phone:
            rows.append([{"text": f"📱 ارسال به شمارهٔ تست ({display_phone(test_phone)})",
                          "callback_data": f"{CALLBACK_PREFIX}demotest:{kind}"}])
        rows.append([{"text": "❌ انصراف", "callback_data": f"{CALLBACK_PREFIX}dx"}])
        self._say(
            chat_id,
            "🎬 دموی پیامک اول\n"
            "پیامی که مشتری می‌گیرد دقیقاً این است (نمونه با اسم «جواد»):\n"
            "┄┄┄┄┄┄┄┄┄┄┄┄\n" + sample + "\n┄┄┄┄┄┄┄┄┄┄┄┄\n\n"
            "برای ارسال دمو، همین‌جا بنویسید و بفرستید:\n"
            "• شمارهٔ موبایل (لازم)  ← مثل: 09121234567\n"
            "• اسم (اختیاری، در خط دوم) ← مثل: جواد رضایی\n\n"
            "نمونهٔ کامل (دو خط):\n09121234567\nجواد رضایی\n\n"
            "اگر اسم ننویسید، پیام با «دوست جان» می‌رود. "
            "پیام واقعی از سیم‌کارت فراز هنر به همان شماره ارسال می‌شود (نه از صف مشتریان).",
            {"inline_keyboard": rows},
        )

    def _demo_callback(self, chat_id, action: str, repo: Repository) -> None:
        if action == "dx":
            repo.set_report_marker(f"{_DEMO_KEY}{chat_id}", "")
            self._say(chat_id, "دمو لغو شد.")
            return
        from src.customer_sms import normalize_iran_mobile
        phone = normalize_iran_mobile(os.getenv("CUSTOMER_SMS_TEST_PHONE", ""))
        if not phone or not self._demo_ready(chat_id, repo):
            return
        text = self._demo_text(1, None)
        repo.set_report_marker(f"{_DEMO_KEY}{chat_id}", "")
        self._send_one(chat_id, repo, phone, text, "دمو")

    def _demo_answer(self, chat_id, text: str, repo: Repository) -> bool:
        """True if `text` was the answer to a pending demo prompt."""
        raw = repo.get_report_marker(f"{_DEMO_KEY}{chat_id}")
        if not raw:
            return False
        try:
            info = json.loads(raw)
            started = datetime.fromisoformat(info["at"])
            kind = int(info["kind"])
        except (ValueError, KeyError, TypeError):
            repo.set_report_marker(f"{_DEMO_KEY}{chat_id}", "")
            return False
        text = (text or "").strip()
        if text.startswith("/") or self._now() - started > _DEMO_WAIT:
            repo.set_report_marker(f"{_DEMO_KEY}{chat_id}", "")
            return False
        phone = name = None
        for line in [ln.strip() for ln in text.splitlines() if ln.strip()]:
            digits = line.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
            if sum(ch.isdigit() for ch in digits) >= 7:
                phone = normalize_iran_mobile(digits)
                if phone is None:
                    self._say(chat_id, "⚠️ شماره معتبر نیست؛ موبایل ۱۱ رقمی (مثل 09121234567) بفرستید.")
                    return True
            else:
                clean = clean_full_name(line)
                if not clean or any(ch.isdigit() for ch in clean) or first_name_of(clean) is None:
                    self._say(chat_id, "⚠️ اسم معتبر نیست؛ فقط حروف (مثلاً «جواد رضایی») بفرستید.")
                    return True
                name = clean
        if phone is None:
            self._say(chat_id, "⚠️ شمارهٔ موبایل را هم بفرستید (خط اول)، مثل:\n09121234567\nجواد رضایی")
            return True
        if not self._demo_ready(chat_id, repo):
            return True
        body = self._demo_text(kind, first_name_of(name) if name else None)
        repo.set_report_marker(f"{_DEMO_KEY}{chat_id}", "")
        self._say(chat_id, f"🎬 ارسال دمو به {display_phone(phone)}:\n┄┄┄┄┄┄┄┄┄┄┄┄\n{body}\n┄┄┄┄┄┄┄┄┄┄┄┄")
        self._send_one(chat_id, repo, phone, body, "دمو")
        return True

    def _start_watch(self, chat_id, route: str, gid: str) -> None:
        threading.Thread(
            target=self._watch_test, args=(chat_id, route, gid), daemon=True
        ).start()

    def _watch_test(self, chat_id, route: str, gid: str, sleep=None, tries: int = 24) -> None:
        import time as _time
        from src.customer_sms import _StateUnavailable
        sleep = sleep or _time.sleep
        state = ""
        for _ in range(tries):  # up to ~2 minutes
            sleep(5)
            try:
                state, reason = self._sms._fetch_state(route, gid)
            except _StateUnavailable:
                continue
            if state in ("Sent", "Delivered"):
                self._say(chat_id, f"✅ پیام تست از گوشی ارسال شد ({state}).")
                return
            if state in ("Failed", "Cancelled", "Cancelling"):
                self._say(chat_id, f"❌ گوشی پیام تست را نفرستاد: {state} {reason}".strip())
                return
        outcome = self._sms.cancel(route, gid)
        self._say(
            chat_id,
            f"⚠️ گوشی تا ۲ دقیقه پیام تست را نفرستاد (وضعیت: {state or 'نامشخص'}). "
            "گوشی آنلاین و اپ روشن است؟ پیام لغو شد." if outcome == "requested"
            else f"⚠️ گوشی تا ۲ دقیقه پیام تست را نفرستاد (وضعیت: {state or 'نامشخص'}); "
            "پیام با ttl منقضی می‌شود.",
        )

    def _clear_request(self, chat_id, repo: Repository) -> None:
        """Empty the saved queue (e.g. the messages were sent by hand)."""
        state = self._load(repo)
        if state and state.get("state") == "running":
            self._say(chat_id, "⏳ ارسال در حال انجام است؛ صف را وسط ارسال نمی‌شود خالی کرد.")
            return
        n = repo.count_pending_customer_sms()
        if n == 0:
            self._say(chat_id, "📭 صف از قبل خالی است.")
            return
        lines = [f"🗑 {n} پیام در صف است و با این کار هیچ‌کدام برای مشتری ارسال نمی‌شود."]
        for platform, order_id, phone in repo.peek_pending_customer_sms(5):
            phone = str(phone)
            masked = f"{phone[:4]}***{phone[-3:]}" if len(phone) >= 8 else phone
            lines.append(f"• {platform} {order_id} — {masked}")
        if n > 5:
            lines.append(f"… و {n - 5} مورد دیگر")
        lines.append("\nسفارش‌هایی که از این به بعد برسند طبق معمول در صف ذخیره می‌شوند.")
        kb = {"inline_keyboard": [
            [{"text": f"🗑 بله، {n} پیام را خالی کن", "callback_data": f"{CALLBACK_PREFIX}clear"}],
            [{"text": "↩️ انصراف", "callback_data": f"{CALLBACK_PREFIX}clearcancel"}],
        ]}
        self._say(chat_id, "\n".join(lines), kb)

    def _clear_answer(self, chat_id, repo: Repository, confirmed: bool) -> None:
        if not confirmed:
            self._say(chat_id, "انصراف داده شد؛ صف دست‌نخورده ماند.")
            return
        state = self._load(repo)
        if state and state.get("state") == "running":
            self._say(chat_id, "⏳ ارسال در حال انجام است؛ بعد از پایانش دوباره امتحان کنید.")
            return
        if state:  # a preview / IP request waiting on the queue is void now
            self._save(repo, None)
        n = repo.skip_all_pending_customer_sms("صف به درخواست اپراتور خالی شد (ارسال دستی)")
        self._say_all(f"🗑 صف پیامک مشتریان خالی شد ({n} پیام حذف شد و ارسال نمی‌شود).")

    def _retry_request(self, chat_id, repo: Repository) -> None:
        state = self._load(repo)
        if state and state.get("state") == "running":
            self._say(chat_id, "⏳ ارسال در حال انجام است؛ بعد از پایانش دوباره امتحان کنید.")
            return
        rows = repo.list_customer_sms_by_status("accepted", 20)
        if not rows:
            self._say(chat_id, "✅ پیام تأییدنشده‌ای نداریم.")
            return
        total = repo.count_customer_sms_by_status().get("accepted", len(rows))
        lines = [f"⏳ {total} پیام را گوشی پذیرفته ولی ارسالش تأیید نشده:"]
        for platform, order_id, phone, _err in rows[:10]:
            lines.append(f"• {platform} {order_id} — {phone}")
        if total > 10:
            lines.append(f"… و {total - 10} مورد دیگر")
        lines.append(
            "\n⚠️ اول در اپ SMS Gateway (بخش پیام‌ها) و پیام‌های ارسالی گوشی چک کنید. "
            "اگر مطمئن هستید ارسال نشده‌اند، تأیید کنید تا به صف برگردند؛ در غیر این صورت "
            "مشتری دو بار پیامک می‌گیرد."
        )
        kb = {"inline_keyboard": [
            [{"text": "✅ ارسال نشده‌اند، به صف برگردان", "callback_data": f"{CALLBACK_PREFIX}retry"}],
            [{"text": "↩️ انصراف", "callback_data": f"{CALLBACK_PREFIX}retrycancel"}],
        ]}
        self._say(chat_id, "\n".join(lines), kb)

    def _retry_answer(self, chat_id, repo: Repository, confirmed: bool) -> None:
        if not confirmed:
            self._say(chat_id, "انصراف داده شد؛ چیزی تغییر نکرد.")
            return
        state = self._load(repo)
        if state and state.get("state") == "running":
            self._say(chat_id, "⏳ ارسال در حال انجام است؛ بعد از پایانش دوباره امتحان کنید.")
            return
        n = repo.requeue_unconfirmed_customer_sms("به درخواست اپراتور دوباره در صف قرار گرفت")
        self._say_all(
            f"🔁 {n} پیام تأییدنشده به صف برگشت. برای ارسال، دکمهٔ «{BUTTON_TEXT}» را بزنید."
        )

    def _apply_route(self, state: dict) -> None:
        ip = state.get("ip")
        self._sms.local_disabled = ip == ""
        self._sms.local_url_override = f"http://{ip}" if ip else None

    # ------------------------------------------------------------------
    # Scheduler tick (every ~10 s)
    # ------------------------------------------------------------------
    def tick(self, repo: Repository, now: datetime | None = None) -> None:
        try:
            if not self._tg.is_configured():
                return
            with self._lock:
                self._tick(repo, now or self._now())
        except Exception:
            log.exception("sms_batch: unexpected error in tick")

    def _release_names(self, repo: Repository, now: datetime | None = None) -> int:
        """Names nobody approved in time go out with the generic greeting."""
        n = self._sms.release_expired_names(repo, now)
        if n:
            self._say_all(
                f"⏱ مهلت تأیید اسم برای {n} پیام تمام شد؛ این پیام‌ها با «دوست جان» ارسال می‌شوند."
            )
        return n

    def _tick(self, repo: Repository, now: datetime) -> None:
        self._release_names(repo, now)
        state = self._load(repo)
        if not state:
            return
        if state["state"] in ("awaiting_ip", "awaiting_confirm"):
            if now - datetime.fromisoformat(state["requested_at"]) > _IP_WAIT:
                self._save(repo, None)
                what = "آی‌پی دریافت نشد" if state["state"] == "awaiting_ip" else "تأیید دریافت نشد"
                self._say_all(f"⌛ {what} و درخواست ارسال لغو شد. پیام‌ها در صف می‌مانند.")
            return
        if state["state"] != "running":
            return

        self._apply_route(state)
        # What did the phone do with what we already handed over?
        failed = self._sms._reconcile(repo, None, now)
        mine = {(p, o) for p, o in state["handed"]}
        failed = [f for f in failed if (f[0], f[1]) in mine]
        if failed:
            self._finish(repo, state, f"گوشی ارسال را ناموفق اعلام کرد: {failed[0][2]}")
            return

        inflight = repo.get_accepted_customer_sms()
        if inflight:
            stall = timedelta(minutes=_env_int("CUSTOMER_SMS_BATCH_STALL_MINUTES", 10))
            oldest = min(datetime.fromisoformat(r[5]) for r in inflight)
            if now - oldest > stall:
                self._finish(
                    repo, state,
                    "گوشی پیام را ظرف چند دقیقه نفرستاد (وضعیت Pending). گوشی آنلاین و اپ روشن است؟",
                )
            return  # wait for confirmation before the next one

        interval = timedelta(seconds=_env_int("CUSTOMER_SMS_BATCH_INTERVAL_SECONDS", 60))
        last = state.get("last_send_at")
        if last and now - datetime.fromisoformat(last) < interval:
            return

        rows = repo.get_batch_pending_customer_sms(state["batch_id"], 1)
        if not rows:
            self._finish(repo, state, None)
            return
        if not state.get("override_quiet") and self._in_quiet_hours(now):
            self._finish(
                repo, state,
                f"ساعت سکوت ({self._quiet_label()}) شروع شد؛ مشتری‌ها نباید شب پیامک بگیرند. "
                "بقیه در صف ماندند و صبح با دکمه ارسال می‌شوند.",
            )
            return
        platform, order_id, phone, _attempts = rows[0]

        if self._status_check is not None:
            try:
                reason = self._status_check(platform, order_id)
            except Exception as exc:
                # Transient network/API hiccups (connection reset, timeout,
                # 5xx...) while re-checking the order against its
                # marketplace must not kill the whole batch over a single
                # blip: skip just this order for now (it stays pending and
                # is retried on a later batch) and keep going. Only a RUN
                # of consecutive failures (CUSTOMER_SMS_STATUS_FAIL_LIMIT,
                # default 5) stops the batch - that signals a real outage
                # (marketplace down, no network) rather than one bad
                # connection, so there's no point burning through the rest
                # of the queue one tick at a time.
                state["status_check_fails"] = state.get("status_check_fails", 0) + 1
                limit = _env_int("CUSTOMER_SMS_STATUS_FAIL_LIMIT", 5)
                log.warning(
                    "sms_batch: status check failed for %s order %s (%d/%d): %s",
                    platform, order_id, state["status_check_fails"], limit, exc,
                )
                if state["status_check_fails"] >= limit:
                    self._finish(
                        repo, state,
                        f"بررسی وضعیت سفارش پشت‌سرهم {limit} بار ناموفق بود - آخرین خطا "
                        f"(سفارش {order_id}, {platform}): {exc}",
                    )
                    return
                self._save(repo, state)
                return  # try the next one on the next tick; this order stays pending
            state["status_check_fails"] = 0
            if reason:
                repo.mark_customer_sms_skipped(platform, order_id, reason)
                state["skipped"].append([platform, order_id, reason])
                self._save(repo, state)
                return  # next one on the next tick, no waiting

        try:
            route, gateway_id = self._sms._send(
                phone,
                build_message(repo.get_customer_sms_first_name(platform, order_id)),
                now,
                ttl=self._ttl_seconds(),
            )
        except CustomerSmsError as exc:
            self._finish(repo, state, f"ارسال سفارش {order_id} ({platform}) ممکن نشد: {exc}")
            return
        repo.mark_customer_sms_accepted(platform, order_id, route, gateway_id, now)
        state["handed"].append([platform, order_id])
        state["routes"][route] = state["routes"].get(route, 0) + 1
        state["last_send_at"] = now.isoformat()
        self._save(repo, state)
        log.info("sms_batch: handed %s order %s to the phone (%s)", platform, order_id, route)

    # ------------------------------------------------------------------
    # Report
    # ------------------------------------------------------------------
    def _cancel_unconfirmed(self, repo: Repository, state: dict) -> dict[tuple[str, str], str]:
        """The batch is ending: every message the phone has not confirmed is
        cancelled at the Cloud so it cannot be delivered hours later. Returns
        {(platform, order_id): outcome} (see CustomerSmsNotifier.cancel)."""
        out: dict[tuple[str, str], str] = {}
        for platform, order_id in state["handed"][-20:]:
            row = repo.get_customer_sms_details(platform, order_id)
            if not row or row[0] != "accepted" or not row[4]:
                continue
            try:
                out[(platform, order_id)] = self._sms.cancel(row[2], row[4])
            except Exception as exc:  # never break the report
                out[(platform, order_id)] = f"error: {exc}"
        return out

    def _finish(self, repo: Repository, state: dict, stop_reason: str | None) -> None:
        cancelled = self._cancel_unconfirmed(repo, state)
        ok = 0
        unconfirmed: list[str] = []
        bad: list[str] = []
        for platform, order_id in state["handed"]:
            row = repo.get_customer_sms_details(platform, order_id)
            status = row[0] if row else "?"
            phone = row[3] if row else ""
            if status == "sent":
                ok += 1
            elif status == "accepted":
                outcome = cancelled.get((platform, order_id))
                note = {
                    "requested": " (لغو شد؛ خودکار به صف برمی‌گردد)",
                    "not_pending": " (⚠️ گوشی آن را برداشته؛ ممکن است ارسال شده باشد)",
                    "unsupported": " (مسیر Local؛ با ttl منقضی می‌شود)",
                }.get(outcome or "", f" ({outcome})" if outcome else "")
                unconfirmed.append(f"{platform} {order_id} — {phone}{note}")
            else:
                bad.append(f"{platform} {order_id} — {phone} ← {(row[1] if row else '') or status}")
        remaining = len(repo.get_batch_pending_customer_sms(state["batch_id"], 10**6))
        lines = [
            "📨 گزارش ارسال پیامک مشتریان",
            f"✅ ارسال‌شده: {ok}",
            f"❌ ناموفق: {len(bad)}",
        ]
        if unconfirmed:
            lines.append(f"⏳ تأیید نشده توسط گوشی: {len(unconfirmed)}")
        if state["skipped"]:
            lines.append(f"⏭ ردشده (لغو/ارسال‌شده/نامعتبر): {len(state['skipped'])}")
        if state.get("stale"):
            lines.append(f"🕰 ردشده به‌خاطر قدیمی بودن: {state['stale']}")
        lines.append(f"📥 باقی‌مانده در صف: {remaining}")
        r = state["routes"]
        lines.append(f"مسیر: Local {r.get('local', 0)} | Cloud {r.get('cloud', 0)}")
        if stop_reason:
            lines.append(f"\n🛑 ارسال متوقف شد: {stop_reason}")
            lines.append("پیام‌های باقی‌مانده در صف ماندند و دفعهٔ بعد که دکمه را بزنید ادامه می‌یابند.")
        else:
            lines.append("\n🏁 ارسال تمام شد.")
        if bad:
            lines.append("\nنیاز به پیگیری (ناموفق):\n" + "\n".join(bad[:10]))
        if unconfirmed:
            lines.append(
                "\nتأییدنشده توسط گوشی (پیام در Cloud لغو می‌شود و نباید بعداً ارسال شود؛ "
                "مواردی که «ممکن است ارسال شده باشد» را روی گوشی چک کنید):\n"
                + "\n".join(unconfirmed[:10])
            )
        if state["skipped"]:
            lines.append(
                "\nردشده‌ها:\n"
                + "\n".join(f"{p} {o} ← {why}" for p, o, why in state["skipped"][:5])
            )
        self._save(repo, None)
        self._sms.local_url_override = None
        self._sms.local_disabled = False
        self._say_all("\n".join(lines))
        log.info("sms_batch: finished ok=%d bad=%d remaining=%d reason=%s", ok, len(bad), remaining, stop_reason)
