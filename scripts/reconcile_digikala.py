"""
READ-ONLY reconciliation: Digikala orders visible through the API vs what the
platform actually synced to Didar.

For each account (digikala, digikala2) it
  1. lists SBS shipments from GET /open-api/v1/ship-by-seller-orders starting
     at --from-id (default: last stored watermark minus --back ids);
  2. compares every shipmentId with data/sync.db: synced_orders,
     ignored_orders and open sync_failures;
  3. prints the shipments that are NOT in any of those (= never reached Didar),
     with status / provider / date so the cause is visible;
  4. optionally (--ids FILE) also checks shipment ids copied from the seller
     panel (one per line) that the API list did not return at all.

It never confirms an order, never writes data/sync.db (opened read-only; the
adapter gets a throw-away temp DB), never talks to Didar/Telegram/SMS.

    python -m scripts.reconcile_digikala
    python -m scripts.reconcile_digikala --account digikala --back 3000
    python -m scripts.reconcile_digikala --from-id 400000000 --ids panel_ids.txt
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path


def _ro(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(db_path).resolve().as_posix()}?mode=ro", uri=True)


def _known(conn: sqlite3.Connection, platform: str) -> tuple[set[str], set[str], set[str]]:
    def col(sql: str) -> set[str]:
        try:
            return {str(r[0]) for r in conn.execute(sql, (platform,))}
        except sqlite3.Error:
            return set()

    synced = col("SELECT source_order_id FROM synced_orders WHERE platform = ?")
    ignored = col("SELECT source_order_id FROM ignored_orders WHERE platform = ?")
    failed = col("SELECT source_order_id FROM sync_failures WHERE platform = ?")
    return synced, ignored, failed


def _strip(sid: str) -> str:
    return sid.removeprefix("digikala-")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--account", choices=["digikala", "digikala2"], action="append")
    ap.add_argument("--db", default="data/sync.db")
    ap.add_argument("--from-id", type=int, default=None)
    ap.add_argument("--back", type=int, default=2000, help="ids below the watermark to start from")
    ap.add_argument("--ids", help="file with shipment ids copied from the seller panel")
    args = ap.parse_args()

    from src.config import settings
    from src.db.repository import Repository

    conn = _ro(args.db)
    rc = 0
    for account in args.account or ["digikala", "digikala2"]:
        cfg = settings.digikala2 if account == "digikala2" else settings.digikala
        if not cfg.base_url or not (cfg.access_token or cfg.refresh_token):
            print(f"[{account}] skipped: not configured")
            continue
        synced, ignored, failed = _known(conn, account)
        synced_ids = {_strip(s) for s in synced}
        ignored_ids = {_strip(s) for s in ignored}
        failed_ids = {_strip(s) for s in failed}
        try:
            wm = conn.execute(
                "SELECT last_shipment_id FROM digikala_shipment_watermark WHERE platform = ?",
                (account,),
            ).fetchone()
        except sqlite3.Error:
            wm = None
        watermark = wm[0] if wm else 0
        start = args.from_id if args.from_id is not None else max(1, watermark - args.back)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Repository(db_path=str(Path(tmp) / "t.db"))
            if account == "digikala2":
                from src.marketplaces.digikala2 import Digikala2Adapter as A
            else:
                from src.marketplaces.digikala import DigikalaAdapter as A
            adapter = A(repository=repo)

            def _no(*_a, **_k):
                raise RuntimeError("reconcile must never call update-status")

            adapter._update_status = _no
            try:
                rows = adapter._fetch_sbs_rows_since_watermark(start, 10**12)
            except Exception as exc:  # noqa: BLE001
                print(f"[{account}] API error: {exc}")
                rc = 1
                continue

        print(f"\n=== {account}: API rows from id {start} (watermark {watermark}): {len(rows)} ===")
        api_ids: set[str] = set()
        missing = []
        kinds: Counter = Counter()
        for r in rows:
            sid = str(r.get("shipmentId"))
            api_ids.add(sid)
            st = (r.get("status") or {}).get("text")
            kinds[(st, bool(r.get("isCancelled")), r.get("isDigiExpress"))] += 1
            if sid in synced_ids or sid in ignored_ids:
                continue
            missing.append((sid, st, r.get("isCancelled"), r.get("isDigiExpress"),
                            r.get("orderDate"), sid in failed_ids))
        print("status/cancelled/digiexpress counts:")
        for k, v in sorted(kinds.items(), key=lambda x: -x[1]):
            print(f"  {k}: {v}")
        print(f"NOT synced and not ignored: {len(missing)}")
        for sid, st, canc, dx, dt, inf in missing:
            tag = " [open failure - retry pending]" if inf else ""
            print(f"  shipment {sid}  status={st} cancelled={canc} digiexpress={dx} date={dt}{tag}")

        if args.ids:
            panel = {x.strip() for x in Path(args.ids).read_text().split() if x.strip().isdigit()}
            gone = sorted(p for p in panel if p not in api_ids and p not in synced_ids and p not in ignored_ids)
            print(f"panel ids not returned by API and not synced: {len(gone)}")
            for p in gone:
                print(f"  shipment {p}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
