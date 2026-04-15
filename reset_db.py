"""Wipe all cataloged models and re-seed from seed_data.json.

Run after editing seed_data.json:

    python reset_db.py

Subscribers and provider rows are left intact. Models for every provider
listed in the JSON are deleted and recreated to match the file exactly.
The check_log is also cleared so the recent-runs view starts fresh.
"""

from __future__ import annotations

from dotenv import load_dotenv

load_dotenv()

from db import init_db, reset_catalog
from seed_data import CATALOG


def main() -> None:
    init_db()
    print(f"Resetting catalog for providers: {list(CATALOG)}")
    total = sum(len(names) for cats in CATALOG.values() for names in cats.values())
    reset_catalog(CATALOG)
    print(f"Done. Re-seeded {total} model entries across {len(CATALOG)} providers.")
    print("Restart the app and click 'Run check now' to re-probe everything.")


if __name__ == "__main__":
    main()
