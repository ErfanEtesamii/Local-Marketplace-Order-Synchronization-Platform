"""
Producer side of the Bale outbox.

The Bale service (src/bale_main.py) never syncs orders; the main service
hands it every per-event message through the shared database.

Off unless BALE_OUTBOX_ENABLED=true.
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from typing import Callable

from src.config import settings
from src.logger import get_logger

log = get_logger(__name__)


def enabled() -> bool:
    return os.getenv("BALE_OUTBOX_ENABLED", "false").strip().lower() == "true"


def mirror(repository, ref_id: str, build_text: Callable[[], str]) -> None:
    """Queue one message for Bale. Never raises: Bale must not break the sync."""
    if not enabled() or settings.dry_run or repository is None:
        return
    try:
        repository.enqueue_bale_message(ref_id, build_text())
    except Exception:
        log.exception("bale_outbox: could not queue %s", ref_id)


def alert_ref(text: str, now: datetime | None = None) -> str:
    """Dedup key for operational alerts. An alert that Telegram could not take
    is re-sent every poll cycle with a new duration line, so that line is left
    out and the same alert is queued at most once per hour."""
    now = now or datetime.now(timezone.utc)
    stable = "\n".join(l for l in text.splitlines() if not l.startswith("⏱"))
    digest = hashlib.sha256(stable.encode("utf-8")).hexdigest()[:16]
    return f"alert:{digest}:{now:%Y%m%d%H}"
