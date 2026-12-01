"""
Sends the NEW پیامک ۱ text to a few numbers you choose, each with its own
first name - a rehearsal before real customers get it. No database, no
marketplace, no Didar.

Without --yes it only PRINTS what would be sent. With --yes it sends for real
through the Cloud route (ttl 5 minutes, so nothing stays queued at the Cloud
if the phone is off).

Usage (project root, venv active):
    python -m scripts.send_name_test --to 09921190031=عرفان --to 09136938054=جواد --to 09043279440=پرنیا
    python -m scripts.send_name_test --yes --to 09921190031=عرفان --to 09136938054=جواد --to 09043279440=پرنیا
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import settings  # noqa: E402,F401  (loads .env)
from src.customer_sms import (  # noqa: E402
    CustomerSmsError, CustomerSmsNotifier, build_message, first_name_of, normalize_iran_mobile,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--to", action="append", required=True, metavar="PHONE=FULL NAME")
    ap.add_argument("--yes", action="store_true", help="really send (default: preview only)")
    args = ap.parse_args()

    jobs = []
    for item in args.to:
        raw, _, full = item.partition("=")
        phone = normalize_iran_mobile(raw)
        if not phone:
            print(f"[ERROR] {raw!r} is not a valid Iranian mobile number")
            return 2
        jobs.append((raw, phone, build_message(first_name_of(full))))

    for raw, _phone, text in jobs:
        print(f"--- {raw}\n{text}\n")
    if not args.yes:
        print("Preview only. Add --yes to send.")
        return 0

    sms = CustomerSmsNotifier()
    sms.local_disabled = True      # Cloud route only
    failed = 0
    for raw, phone, text in jobs:
        try:
            route, gid = sms._send(phone, text, ttl=300)
            print(f"[OK] {raw} -> {route} (id={gid})")
        except CustomerSmsError as exc:
            failed += 1
            print(f"[FAIL] {raw}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
