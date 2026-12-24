"""
Entry point of the Bale service:  python -m src.bale_main

A messenger only. It sends what the main service queued in bale_outbox,
answers /report and sends the periodic reports. It must never sync: no
SyncEngine, marketplace adapter, SMS sender or Didar write belongs here -
a second sync on the same database would duplicate deals and SMS.
The manual customer-SMS button stays in Telegram only (sms_batch is None).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler

from src.bale import BaleNotifier
from src.config import settings
from src.db.repository import Repository
from src.logger import get_logger
from src.sources import configured_source_names

log = get_logger(__name__)

# Older queued messages are dropped, so a long outage does not flood the chats.
MAX_AGE = timedelta(hours=24)
MAX_BACKOFF_SECONDS = 600


def drain_outbox(bale: BaleNotifier, repository: Repository, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    expired = repository.expire_bale_messages(now - MAX_AGE)
    if expired:
        log.warning("bale: dropped %d queued message(s) older than 24h", expired)
    if settings.dry_run or not bale.is_configured():
        return
    for row_id, ref_id, text, attempts in repository.get_due_bale_messages(now):
        try:
            bale._send(text)
        except Exception as exc:
            delay = min(5 * 2 ** min(attempts, 10), MAX_BACKOFF_SECONDS)
            repository.record_bale_failure(row_id, str(exc), now + timedelta(seconds=delay))
            log.error("bale: failed to send %s, retry in %ss: %s", ref_id, delay, exc)
            return  # most likely an outage: do not hammer the API with the rest
        repository.mark_bale_message_sent(row_id)
        log.info("bale: sent %s", ref_id)


def open_shared_repository() -> Repository:
    """Refuse to start on a missing file: a wrong DB_PATH would silently create
    an empty database and the service would look healthy while sending nothing."""
    if not Path(settings.db_path).is_file():
        sys.exit(
            f"DB_PATH={settings.db_path!r} does not exist. Set it to the main "
            "service's database, e.g. C:\\OrderSyncPlatform\\data\\sync.db"
        )
    return Repository()


def build_scheduler(bale: BaleNotifier, repository: Repository) -> BlockingScheduler:
    names = configured_source_names()
    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(drain_outbox, "interval", seconds=5, args=[bale, repository])
    scheduler.add_job(
        bale.poll_updates, "interval",
        seconds=int(os.getenv("BALE_REPORT_PICKER_POLL_SECONDS", "3")),
        args=[repository, names],
    )
    scheduler.add_job(
        bale.check_and_send_reports, "interval",
        seconds=settings.poll_interval_seconds,
        args=[repository, names],
    )
    return scheduler


def run_forever() -> None:
    bale = BaleNotifier()
    if not bale._has_credentials():
        sys.exit("BALE_BOT_TOKEN and at least one BALE_CHAT_ID_N are required in .env")
    repository = open_shared_repository()
    scheduler = build_scheduler(bale, repository)
    log.info("bale service starting - database %s", settings.db_path)
    bale.check_and_send_reports(repository, configured_source_names())
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("bale service shutting down")


if __name__ == "__main__":
    run_forever()
