"""Read-only Starling Bank API v2 ingestion script.

Fetches settled account transactions and Savings Spaces metadata using a
Personal Access Token stored in the ``STARLING_PAT`` environment variable and
writes normalized JSON files into ``data/private/`` (git-ignored).

Required read-only Starling Developer scopes:
    - ``account:read``
    - ``balance:read``
    - ``transaction:read``
    - ``savings-goal:read``

Usage:
    STARLING_PAT=... python scripts/fetch_starling.py --from-date 2026-01-01 --to-date 2026-12-31
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import requests

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional convenience dependency
    load_dotenv = None


BASE_URL = "https://api.starlingbank.com"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
PRIVATE_DATA_DIR = PROJECT_ROOT / "data" / "private"


class StarlingReadOnlyClient:
    """Minimal read-only client for the Starling Bank v2 REST API."""

    def __init__(self, personal_access_token: str, base_url: str = BASE_URL, timeout_s: int = 30) -> None:
        if not personal_access_token or not personal_access_token.strip():
            raise ValueError("STARLING_PAT is empty. Provide a valid read-only Personal Access Token.")
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {personal_access_token.strip()}",
                "Accept": "application/json",
                "User-Agent": "uk-deposit-tracker/0.1 (read-only)",
            }
        )

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        response = self._session.get(url, params=params, timeout=self.timeout_s)
        response.raise_for_status()
        return response.json()

    def get_accounts(self) -> list[dict[str, Any]]:
        """GET /api/v2/accounts — list accounts for the authenticated holder."""
        payload = self._get("/api/v2/accounts")
        return payload.get("accounts", [])

    def get_balance(self, account_uid: str) -> dict[str, Any]:
        """GET /api/v2/accounts/{accountUid}/balance — read current account balance."""
        return self._get(f"/api/v2/accounts/{account_uid}/balance")

    def get_spaces(self, account_uid: str) -> dict[str, Any]:
        """GET /api/v2/account/{accountUid}/spaces — read Savings & Spending Spaces."""
        return self._get(f"/api/v2/account/{account_uid}/spaces")

    def get_settled_transactions(
        self,
        account_uid: str,
        min_date: date,
        max_date: date,
    ) -> list[dict[str, Any]]:
        """GET /api/v2/feed/account/{accountUid}/settled-transactions-between."""
        params = {
            "minTransactionTimestamp": f"{min_date.isoformat()}T00:00:00.000Z",
            "maxTransactionTimestamp": f"{max_date.isoformat()}T23:59:59.999Z",
        }
        payload = self._get(
            f"/api/v2/feed/account/{account_uid}/settled-transactions-between",
            params=params,
        )
        return payload.get("feedItems", [])


def normalize_feed_item(item: dict[str, Any]) -> dict[str, Any]:
    """Flatten a Starling v2 feedItem into the bronze JSON schema."""
    amount = item.get("amount") or {}
    return {
        "feed_item_uid": item.get("feedItemUid"),
        "transaction_time": item.get("transactionTime"),
        "settlement_time": item.get("settlementTime"),
        "counter_party_name": item.get("counterPartyName") or "UNKNOWN",
        "reference": item.get("reference") or "",
        "source": item.get("source") or "UNKNOWN",
        "direction": item.get("direction") or "OUT",
        "amount_minor_units": int(amount.get("minorUnits", 0)),
        "currency": amount.get("currency") or "GBP",
        "spending_category": item.get("spendingCategory") or "UNCATEGORISED",
        "status": item.get("status") or "SETTLED",
    }


def fetch_and_save(
    from_date: date,
    to_date: date,
    output_dir: Path = PRIVATE_DATA_DIR,
    currency: str = "GBP",
) -> None:
    if load_dotenv is not None:
        load_dotenv(PROJECT_ROOT / ".env")

    token = os.getenv("STARLING_PAT")
    if not token:
        print(
            "Error: STARLING_PAT environment variable is not set.\n"
            "Create a read-only Personal Access Token in the Starling Developer Portal "
            "and export STARLING_PAT before running this script.",
            file=sys.stderr,
        )
        sys.exit(1)

    client = StarlingReadOnlyClient(personal_access_token=token)
    accounts = client.get_accounts()
    target_account = next((a for a in accounts if a.get("currency") == currency), None)
    if target_account is None:
        raise RuntimeError(f"No {currency} account found via /api/v2/accounts.")

    account_uid = target_account["accountUid"]
    raw_items = client.get_settled_transactions(account_uid, min_date=from_date, max_date=to_date)
    normalized = [normalize_feed_item(item) for item in raw_items]

    output_dir.mkdir(parents=True, exist_ok=True)
    tx_path = output_dir / "starling_transactions.json"
    with tx_path.open("w", encoding="utf-8") as fh:
        json.dump(normalized, fh, indent=2)
    print(f"Saved {len(normalized)} Starling settled transactions -> {tx_path}")

    summary: dict[str, Any] = {}
    for label, fetcher in (
        ("balance", lambda: client.get_balance(account_uid)),
        ("spaces", lambda: client.get_spaces(account_uid)),
    ):
        try:
            summary[label] = fetcher()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "unknown"
            print(
                f"Warning: skipping optional Starling '{label}' endpoint (HTTP {status} - check PAT scope).",
                file=sys.stderr,
            )

    if summary:
        summary_path = output_dir / "starling_account_summary.json"
        with summary_path.open("w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=2)
        print(f"Saved Starling summary ({', '.join(summary.keys())}) -> {summary_path}")


def main() -> None:
    default_to = date.today()
    default_from = default_to - timedelta(days=365)

    parser = argparse.ArgumentParser(
        description="Fetch settled transactions from Starling Bank read-only API v2."
    )
    parser.add_argument(
        "--from-date",
        type=date.fromisoformat,
        default=default_from,
        help="Start date inclusive (YYYY-MM-DD, default: 365 days ago)",
    )
    parser.add_argument(
        "--to-date",
        type=date.fromisoformat,
        default=default_to,
        help="End date inclusive (YYYY-MM-DD, default: today)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=PRIVATE_DATA_DIR,
        help="Git-ignored output directory (default: data/private)",
    )
    args = parser.parse_args()
    fetch_and_save(from_date=args.from_date, to_date=args.to_date, output_dir=args.output_dir)


if __name__ == "__main__":
    main()
