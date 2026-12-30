"""
Backfill the photo (and the activity, if missing) of Digikala FBD deals.

    python -m scripts.repair_warehouse_ship_photos --probe <deal_id>
    python -m scripts.repair_warehouse_ship_photos              # report only
    python -m scripts.repair_warehouse_ship_photos --apply

A deal whose ship activity already has a file (e.g. added by hand) is
skipped; so is any deal for which Didar's answer cannot be verified.
Image URLs come from the logs ("failed to download ...") and from
Digikala's current active list.
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.config import settings
from src.db.repository import Repository
from src.didar.activity_client import DidarActivityClient, activity_has_attachment
from src.didar.warehouse_service import DidarWarehouseSyncService
from src.marketplaces.digikala_warehouse import DigikalaWarehouseAdapter

_FAILED = re.compile(r"failed to download product image '([^']+)' for FBD item (\d+)")


def image_urls_from_logs(log_dir: Path) -> dict[str, str]:
    urls: dict[str, str] = {}
    for path in sorted(log_dir.glob("*.log*")):
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                match = _FAILED.search(line)
                if match:
                    urls[match.group(2)] = match.group(1)
    return urls


def probe(deal_id: str) -> None:
    client = DidarActivityClient()
    for is_done in (False, True):
        body = {"Criteria": {"DealId": deal_id, "IsDone": is_done}, "From": 0, "Limit": 100}
        print(f"--- IsDone={is_done}")
        print(json.dumps(client._post("/activity/search", json=body), ensure_ascii=False, indent=1)[:6000])
    activities = client.find_ship_activities(deal_id)
    if activities is None:
        print("RESULT: could not verify (search response not understood)")
    else:
        print("RESULT:", [(a["Id"], activity_has_attachment(a)) for a in activities])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", metavar="DEAL_ID")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--since", default="2026-12-19")
    parser.add_argument("--log-dir", default="logs")
    args = parser.parse_args()
    if args.probe:
        return probe(args.probe)
    apply = args.apply and not settings.dry_run

    repo = Repository()
    urls = image_urls_from_logs(Path(args.log_dir))
    due_dates: dict[str, datetime] = {}
    try:
        for item in DigikalaWarehouseAdapter(repository=repo).fetch_new_warehouse_shipments():
            if item.product_image_url:
                urls[item.source_shipment_id] = item.product_image_url
            if item.commitment_date:
                due_dates[item.source_shipment_id] = item.commitment_date
    except Exception as exc:  # noqa: BLE001 - the logs alone still work
        print(f"warning: could not read Digikala's active list ({exc}); using logs only")

    service = DidarWarehouseSyncService(repository=repo)
    since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
    totals: dict[str, int] = {}
    for source, item_id, deal_id, synced_at in repo.get_warehouse_shipments_since(since):
        due = due_dates.get(item_id) or datetime.fromisoformat(synced_at) + timedelta(days=2)
        row = {
            "source": source, "source_shipment_id": item_id, "didar_deal_id": deal_id,
            "image_url": urls.get(item_id), "due_date": due.isoformat(),
        }
        try:
            status = service.repair(row, apply=apply)
        except Exception as exc:  # noqa: BLE001 - keep going with the rest
            status = f"error: {exc}"
        if status == "no_image":
            status = "activity_ok_image_url_unknown"
        if apply and status in ("has_photo", "repaired"):
            repo.finish_ship_repair(source, item_id)
        if not row["image_url"] and status in ("repaired", "needs_activity"):
            status += " (no image url - add the photo by hand)"
        totals[status] = totals.get(status, 0) + 1
        print(f"{item_id}  deal={deal_id}  {status}")
    print("\n", totals, "" if apply else " (report only - nothing was written)")


if __name__ == "__main__":
    main()
