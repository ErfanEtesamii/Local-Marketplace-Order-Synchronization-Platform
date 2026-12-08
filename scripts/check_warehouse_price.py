"""
Read-only check: what does Digikala's FBD API ("ارسال به انبار") return as
selling_price / total_price for a given item?  Compares it with the price you
see on the product page (default 36,000,000 Rial = 3,600,000 Toman).

Save as:  scripts/check_warehouse_price.py   (inside the project)
Run from the project root, venv activated (VS Code terminal):

    python -m scripts.check_warehouse_price --title فیروزه
    python -m scripts.check_warehouse_price --order-id 1188449999
    python -m scripts.check_warehouse_price --title فیروزه --page-price-rial 36000000

Notes:
  * READ-ONLY (GET only). Uses the same token cache as the live sync.
  * Only ACTIVE items are listed by this endpoint; a delivered item won't show.
"""
from __future__ import annotations

import argparse
import json
from decimal import Decimal, InvalidOperation

from src.http_utils import DIGIKALA_USER_AGENT
from scripts.probe_digikala_warehouse import ORDERS_PATH, WarehouseProbe, _rows_of

PAGE_SIZE = 50
MAX_PAGES = 10


def dec(v):
    try:
        return Decimal(str(v))
    except (InvalidOperation, TypeError, ValueError):
        return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", help="substring of the product title")
    ap.add_argument("--order-id", help="Digikala order_id or order_item_id")
    ap.add_argument("--page-price-rial", type=Decimal, default=Decimal("36000000"),
                    help="price shown on the product page, in Rial (default 36,000,000)")
    args = ap.parse_args()

    probe = WarehouseProbe()
    # Digikala rejects requests without the trusted-bot User-Agent
    # ("Invalid User-Agent!" 401) - same header the live adapter sends.
    probe._client.headers["User-Agent"] = DIGIKALA_USER_AGENT
    matches = []
    all_rows = []
    try:
        for page in range(1, MAX_PAGES + 1):
            resp = probe.get(ORDERS_PATH, {"page": page, "size": PAGE_SIZE,
                                           "sort": "order_created_at", "order": "desc"})
            if not resp.is_success:
                print(f"HTTP {resp.status_code}: {resp.text[:500]}")
                return
            rows, _shape = _rows_of(resp.json())
            for r in rows:
                if not isinstance(r, dict):
                    continue
                title = str(r.get("product_variant_title") or r.get("product_title") or r.get("title") or "")
                ids = {str(r.get("order_id")), str(r.get("order_item_id")), str(r.get("id"))}
                all_rows.append((r, title))
                if args.order_id and args.order_id not in ids:
                    continue
                if args.title and args.title not in title:
                    continue
                matches.append(r)
            if len(rows) < PAGE_SIZE:
                break
    finally:
        probe.close()

    if not args.title and not args.order_id:
        matches = [r for r, _ in all_rows]
    if not matches:
        print("No matching ACTIVE item found (maybe already delivered, or id/title differs).")
        print(f"All {len(all_rows)} active FBD item(s) the API returned:")
        print(f"{'order_item_id':<14}{'order_id':<14}{'selling_price':<15}{'qty':<5}title")
        for r, title in all_rows:
            print(f"{str(r.get('order_item_id') or r.get('id')):<14}{str(r.get('order_id')):<14}"
                  f"{str(r.get('selling_price')):<15}{str(r.get('quantity')):<5}{title[:60]}")
        return

    for r in matches:
        sp, qty, tp = dec(r.get("selling_price")), dec(r.get("quantity")), dec(r.get("total_price"))
        print("=" * 70)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        print("-" * 70)
        print(f"selling_price (API)   : {sp}")
        print(f"quantity              : {qty}")
        print(f"total_price (API)     : {tp}")
        print(f"page price (Rial)     : {args.page_price_rial}")
        if sp is not None:
            diff = sp - args.page_price_rial
            pct = diff / args.page_price_rial * 100
            print(f"difference            : {diff} Rial  ({diff / 10} Toman, {pct:.2f}%)")
        extra = {k: v for k, v in r.items()
                 if any(w in k.lower() for w in ("price", "discount", "fee", "tax", "commission", "amount"))}
        print(f"all money-like fields : {extra}")


if __name__ == "__main__":
    main()