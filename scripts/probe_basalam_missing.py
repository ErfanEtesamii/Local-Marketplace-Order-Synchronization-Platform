"""
READ-ONLY: which Basalam parcels does the API return vs what was synced?

Pages GET /v3/vendor-parcels over a wide window (default 30 days of
created_at, NOT the adapter's 72 h) and lists every parcel with its parcel
id, underlying order id (order.id = the code shown in the seller panel),
paid_at, parcel created_at and status, flagging the ones that are not in
data/sync.db (synced_orders / ignored_orders).

Use it to find orders visible in the Basalam panel that the bot never saw:
if a panel order code is missing from this list, the API does not return it
(the problem is on Basalam's side / the filter); if it is listed as NOT
synced, the sync dropped it (window / dedup).

    python -m scripts.probe_basalam_missing
    python -m scripts.probe_basalam_missing --days 45 --order 61041719 --order 60905050

Never writes anything; the DB is opened read-only.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def classify(parcels: list[dict], synced: set[str], ignored: set[str]) -> list[dict]:
    rows = []
    for p in parcels:
        order = p.get("order") or {}
        pid = str(p.get("id"))
        rows.append({
            "parcel_id": pid,
            "order_id": str(order.get("id", "")),
            "paid_at": str(order.get("paid_at") or ""),
            "created_at": str(p.get("created_at") or ""),
            "status": str((p.get("status") or {}).get("title", "")),
            "synced": pid in synced,
            "ignored": pid in ignored,
        })
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--db", default="data/sync.db")
    ap.add_argument("--order", action="append", default=[], help="panel order code to look for")
    args = ap.parse_args()

    from src.marketplaces.basalam import BasalamAdapter

    conn = sqlite3.connect(f"file:{Path(args.db).resolve().as_posix()}?mode=ro", uri=True)

    def col(sql):
        return {str(r[0]) for r in conn.execute(sql)}

    synced = col("SELECT source_order_id FROM synced_orders WHERE platform='basalam'")
    ignored = col("SELECT source_order_id FROM ignored_orders WHERE platform='basalam'")

    adapter = BasalamAdapter()
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat()
    parcels, cursor = [], None
    while True:
        params = {"created_at[gte]": since, "sort": "estimate_send_at:desc", "per_page": 30}
        if cursor:
            params["cursor"] = cursor
        payload = adapter._get("/v3/vendor-parcels", params=params)
        data = payload.get("data", [])
        parcels.extend(data)
        cursor = payload.get("next_cursor")
        if not cursor or not data:
            break

    rows = classify(parcels, synced, ignored)
    print(f"API returned {len(rows)} parcels since {since[:10]}")
    for r in sorted(rows, key=lambda x: x["paid_at"]):
        flag = "synced" if r["synced"] else ("IGNORED" if r["ignored"] else "NOT SYNCED")
        print(f"  parcel {r['parcel_id']} order {r['order_id']} paid={r['paid_at'][:16]} "
              f"created={r['created_at'][:16]} [{r['status']}] {flag}")
    if args.order:
        seen = {r["order_id"] for r in rows}
        for o in args.order:
            print(f"panel order {o}: {'returned by API' if o in seen else 'NOT returned by the API list'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
