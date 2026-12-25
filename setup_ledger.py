#!/usr/bin/env python3
"""Run once. Posts the small "Raven ledger" message the bot uses to remember its place,
then prints the message id to set as LEDGER_MESSAGE_ID.

    python setup_ledger.py                     start from now
    python setup_ledger.py --since 2026-12-14  also send posts published since that date (UTC)
"""
import argparse
import getpass
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from instagram import TARGET_USERS
from tracking import DiscordError, Ledger, discord_request

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("--since", type=lambda s: datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc))
args = parser.parse_args()

url = getpass.getpass("Webhook URL for the ledger (typing stays hidden): ").strip()
if "/api/webhooks/" not in url:
    sys.exit("That is not a Discord webhook URL.")

mark = int(args.since.timestamp() if args.since else time.time())
base, _, query = url.partition("?")
try:
    resp = discord_request(
        "POST",
        f"{base.rstrip('/')}?wait=true" + (f"&{query}" if query else ""),
        # 4096 = post silently, without a notification
        json={"content": Ledger.render({u: mark for u in TARGET_USERS}), "flags": 4096},
    )
except DiscordError as e:
    sys.exit(f"Failed: {e}")
print(f"Done. Set LEDGER_MESSAGE_ID to {resp.json()['id']}")
