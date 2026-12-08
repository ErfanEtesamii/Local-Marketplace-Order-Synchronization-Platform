"""
Rehearsal of the compact express SMS ("⚡🔴 12-دیجی / شماره / کالا / شهر").

Sends a SAMPLE message (fake order, nothing is written to the database) to
the configured express recipients whose NAME contains one of the --only
words, e.g. اعتصامی, ترابی, روابط.

Without --yes it only PRINTS what would be sent.

Usage (project root, venv active):
    python -m scripts.send_express_sms_test --only اعتصامی --only ترابی --only روابط
    python -m scripts.send_express_sms_test --yes --only اعتصامی --only ترابی --only روابط
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import settings  # noqa: E402,F401  (loads .env)
from src.marketplaces.base import NormalizedOrder, OrderItem  # noqa: E402
from src.modir_payamak import ModirPayamakNotifier  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", action="append", required=True, help="part of the recipient name")
    ap.add_argument("--source", default="digikala")
    ap.add_argument("--seq", type=int, default=12)
    ap.add_argument("--yes", action="store_true", help="really send (default: preview only)")
    args = ap.parse_args()

    order = NormalizedOrder(
        source=args.source,
        source_order_id="345678905",
        order_number="345678905",
        created_at=datetime.now(timezone.utc),
        total_price=Decimal("100000"),
        status="confirmed",
        items=[OrderItem(sku="T1", title="قندان نقلی خاتم", quantity=1,
                         unit_price=Decimal("100000"), final_price=Decimal("100000"))],
        shipping_method="EXPRESS",
    )

    notifier = ModirPayamakNotifier()
    if not notifier.is_configured():
        print("[ERROR] MODIR_PAYAMAK_TOKEN / FROM_NUMBER / recipients are not set in .env")
        return 2
    targets = [(p, n) for p, n in notifier._recipients if any(w in n for w in args.only)]
    if not targets:
        print("[ERROR] no recipient name matches:", args.only)
        print("configured names:", [n for _, n in notifier._recipients])
        return 2

    text = notifier._format_message("", order, args.seq)
    for phone, name in targets:
        print(f"--- {name} ({phone})\n{text}\n")
    if not args.yes:
        print("Preview only. Add --yes to send.")
        return 0
    failed = 0
    for phone, name in targets:
        try:
            notifier._send(phone, text)
            print(f"[OK] {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[FAIL] {name}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
