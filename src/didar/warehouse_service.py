"""
Didar sync service for Digikala FBD items ("ارسال به انبار دیجی‌کالا").

WHY A SEPARATE FILE FROM service.py: DidarSyncService.sync_order() is
the CUSTOMER-order flow - Contact upsert, then Deal, then the six-item
post-sale checklist. None of those three steps applies here: this source
has no customer to upsert (the endpoint exposes no customer field at
all), its Deal is built by different methods
(create_warehouse_shipment_deal, see deal_client.py), and it gets
exactly ONE activity instead of the checklist. Putting this in
service.py would mean branching that method on source inside a class the
whole customer pipeline depends on; a separate service keeps
service.py's tests and behaviour untouched.

NO DidarContactClient IS CONSTRUCTED OR CALLED ANYWHERE IN THIS FILE.
That is the point - a placeholder/fake Contact per FBD item was
explicitly rejected (it would pollute the CRM's contact list with people
who don't exist).

FLOW, in order:
    1. Ask Didar itself whether this item already has a Deal
       (find_existing_warehouse_deal_id) - the local dedupe table can't
       see a Deal created by a request whose response never came back.
       If found: return that Id and do NOTHING else - in particular, no
       second ship Activity is created for a deal that already has one.
    2. Create the Deal. This one is NOT fire-and-forget: if it raises,
       the caller must not mark the item as synced, so the next poll
       retries it (see sync_engine.py's _sync_warehouse_source).
    3. Create the single "ارسال محصول" Activity with the product photo
       attached - fire-and-forget, exactly like the post-sale checklist:
       a missing activity or photo is visible and fixable by hand in
       Didar, while a failed Deal would be invisible.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx

from src.config import settings
from src.db.repository import Repository
from src.didar.activity_client import DidarActivityClient, activity_has_attachment
from src.didar.deal_client import DidarDealClient
from src.logger import get_logger
from src.marketplaces.warehouse_base import WarehouseShipmentItem

log = get_logger(__name__)

# Same 2-day fallback, and the same reasoning, as
# activity_client.py's _DEFAULT_SHIP_DELAY - copied rather than imported
# so that module's private constant stays private and a change there is
# a deliberate decision here too. Only used when Digikala didn't return
# a commitment_date for the item; a date is never invented beyond this
# documented, client-approved default.
_DEFAULT_SHIP_DELAY = timedelta(days=2)

# Waits (seconds) between photo download attempts - the image CDN fails
# intermittently from the client's server (DNS / connection reset).
_DOWNLOAD_RETRY_DELAYS = (2.0, 5.0, 10.0)
_sleep = time.sleep

# Pending-repair queue: exponential backoff, then give up.
_REPAIR_FIRST_DELAY = timedelta(minutes=5)
_REPAIR_MAX_DELAY = timedelta(hours=6)
_REPAIR_GIVE_UP_AFTER = timedelta(days=7)
_REPAIR_BATCH = 5


class DidarWarehouseSyncService:
    def __init__(
        self,
        deal_client: DidarDealClient | None = None,
        activity_client: DidarActivityClient | None = None,
        repository: Repository | None = None,
    ) -> None:
        self._deals = deal_client or DidarDealClient()
        self._activities = activity_client or DidarActivityClient()
        self._repo = repository

    def sync_shipment(self, item: WarehouseShipmentItem) -> str:
        """Create (or find) this FBD item's Didar Deal and return its Id."""
        existing_deal_id = self._deals.find_existing_warehouse_deal_id(item)
        if existing_deal_id:
            log.info(
                "didar: FBD item %s already has deal %s - not creating a second "
                "deal or a second ship activity",
                item.source_shipment_id, existing_deal_id,
            )
            # The earlier run may have died before the activity: queue a
            # check (the repair pass asks Didar before touching anything).
            if not settings.dry_run:
                self._enqueue(item, existing_deal_id)
            return existing_deal_id

        if settings.dry_run:
            # DRY_RUN (see config.Settings.dry_run docstring): the lookup
            # above already happened for real - only the WRITE (Deal
            # create -> ship Activity) is skipped. A stable fake id (not
            # a real Didar id, so it can never collide with one) lets the
            # caller's normal mark_warehouse_shipment_synced()/
            # mark_deal_notified() flow run unchanged during the test.
            fake_deal_id = f"DRY_RUN-fbd-{item.source_shipment_id}"
            log.info(
                "didar: [DRY_RUN] would sync FBD item %s (order %s) -> deal+ship-activity "
                "(no real Didar write made) -> %s",
                item.source_shipment_id, item.order_id, fake_deal_id,
            )
            return fake_deal_id

        deal_id = self._deals.create_warehouse_shipment_deal(item)
        log.info(
            "didar: synced FBD item %s (order %s) -> deal=%s",
            item.source_shipment_id, item.order_id, deal_id,
        )

        # Queued BEFORE the attempt and cleared only on full success, so
        # neither an error nor a service restart can lose it.
        self._enqueue(item, deal_id)
        images = _fetch_warehouse_product_images(item)
        activity_id, attached = self._activities.create_ship_only_activity(
            deal_id=deal_id,
            due_date=_ship_due_date(item),
            ship_attachments=images,
        ) or (None, False)
        if self._repo is not None and activity_id:
            if attached and (images or not item.product_image_url):
                self._repo.finish_ship_repair(item.source, item.source_shipment_id)
            else:
                self._repo.set_ship_repair_activity(item.source, item.source_shipment_id, activity_id)
        return deal_id

    def _enqueue(self, item: WarehouseShipmentItem, deal_id: str) -> None:
        if self._repo is None:
            return
        self._repo.enqueue_ship_repair(
            item.source, item.source_shipment_id, deal_id,
            image_url=item.product_image_url,
            due_date=_ship_due_date(item),
            next_attempt_at=datetime.now(timezone.utc) + _REPAIR_FIRST_DELAY,
        )

    def process_pending_repairs(self) -> None:
        """Retry queued activities/photos. Never raises."""
        if self._repo is None or settings.dry_run or not settings.digikala_warehouse_repair_enabled:
            return
        now = datetime.now(timezone.utc)
        for row in self._repo.get_due_ship_repairs(now, _REPAIR_BATCH):
            try:
                status = self.repair(row, apply=True)
            except Exception as exc:  # noqa: BLE001 - must not break the poll
                status = f"error: {type(exc).__name__}: {exc}"
            item_id = row["source_shipment_id"]
            if status in ("has_photo", "repaired", "no_image"):
                self._repo.finish_ship_repair(row["source"], item_id)
                log.info("didar: FBD item %s ship activity repair finished (%s)", item_id, status)
            elif now - datetime.fromisoformat(row["created_at"]) > _REPAIR_GIVE_UP_AFTER:
                self._repo.finish_ship_repair(row["source"], item_id)
                log.error(
                    "didar: giving up on FBD item %s (deal %s) after %s - fix it by hand (%s)",
                    item_id, row["didar_deal_id"], _REPAIR_GIVE_UP_AFTER, status,
                )
            else:
                delay = min(_REPAIR_FIRST_DELAY * 2 ** min(row["attempts"], 10), _REPAIR_MAX_DELAY)
                self._repo.postpone_ship_repair(row["source"], item_id, now + delay, status)
                log.warning("didar: FBD item %s repair not done (%s), next try in %s", item_id, status, delay)

    def repair(self, row: dict, apply: bool) -> str:
        """Bring one deal's ship activity up to date, touching nothing
        that already has a file. With apply=False only reads Didar."""
        url = row["image_url"]
        images = []
        if url and apply:
            # Downloaded BEFORE asking Didar, so the "already has a
            # photo?" answer is as fresh as possible when we upload.
            images = _download_image(url, row["source_shipment_id"])
        activities = self._activities.find_ship_activities(row["didar_deal_id"])
        if activities is None:
            return "unverified"
        states = [activity_has_attachment(a) for a in activities]
        if True in states:
            return "has_photo"
        if None in states and url:
            return "unverified"
        if activities and not url:
            return "no_image"
        if not apply:
            return "needs_photo" if activities else "needs_activity"
        if url and not images:
            return "download_failed"
        if activities:
            activity_id = str(activities[0]["Id"])
            attached = self._activities.attach_photos_to_activity(
                activity_id, images, deal_id=row["didar_deal_id"]
            )
        else:
            activity_id, attached = self._activities.create_ship_only_activity(
                deal_id=row["didar_deal_id"],
                due_date=datetime.fromisoformat(row["due_date"]),
                ship_attachments=images,
            )
            if not activity_id:
                return "activity_failed"
        return "repaired" if attached else "upload_failed"


def _ship_due_date(item: WarehouseShipmentItem) -> datetime:
    """commitment_date (the date Digikala itself expects the goods) is
    the real anchor whenever the API returned one. Otherwise the same
    created_at + 2 days fallback the post-sale checklist uses for
    sources with no real ship time - logged, so a due date that came
    from the fallback is never mistaken for one Digikala supplied."""
    if item.commitment_date is not None:
        return item.commitment_date
    due = item.created_at + _DEFAULT_SHIP_DELAY
    log.info(
        "didar: FBD item %s has no commitment_date - defaulting the ship "
        "activity's due date to created_at + %s",
        item.source_shipment_id, _DEFAULT_SHIP_DELAY,
    )
    return due


def _fetch_warehouse_product_images(
    item: WarehouseShipmentItem,
) -> list[tuple[bytes, str, str]]:
    """
    Downloads this item's product photo so it can be attached to the
    ship Activity. Copy of src/didar/service.py's
    _fetch_product_images() logic, narrowed to the single photo this
    source has (one row = one product), per the project's
    copy-don't-share convention for per-source code - INCLUDING its
    filename bugfix:

    the filename must come from the URL's PATH only, never the raw
    string. Digikala's CDN puts image-transform params in the query
    string using "/" as a separator
    (".../x.jpg?x-oss-process=image/resize,m_lfit/quality,q_60"), so
    taking the text after the last "/" of the whole URL yields
    "quality,q_60" - confirmed live in production, where every single
    "ارسال محصول" attachment was literally named that.

    Returns [] - never raises - when there is no image URL or the
    download fails: a photo must never be the reason an item fails to
    sync.
    """
    if not item.product_image_url:
        return []
    return _download_image(item.product_image_url, item.source_shipment_id)


def _download_image(url: str, item_id: str) -> list[tuple[bytes, str, str]]:
    delays = list(_DOWNLOAD_RETRY_DELAYS)
    while True:
        try:
            resp = httpx.get(url, timeout=30.0, follow_redirects=True)
            resp.raise_for_status()
            break
        except Exception as exc:
            if not delays:
                log.exception(
                    "didar: failed to download product image %r for FBD item %s - "
                    "continuing without a ship attachment",
                    url, item_id,
                )
                return []
            log.warning("didar: image download for FBD item %s failed (%s), retrying", item_id, exc)
            _sleep(delays.pop(0))

    content_type = resp.headers.get("content-type", "application/octet-stream").split(";")[0]
    path = urlparse(url).path
    filename = path.rstrip("/").rsplit("/", 1)[-1] or "product.jpg"
    return [(resp.content, filename, content_type)]
