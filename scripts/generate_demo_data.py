"""Generate 12 months of realistic synthetic UK Starling + Amex transactions.

Produces deterministic synthetic banking data in ``data/demo/`` so the full
DuckDB + dbt Core lakehouse pipeline can be run and showcased publicly with
zero real personal financial data.

Outputs:
    - ``data/demo/starling_transactions.json``: Starling API v2-shaped settled feed items
    - ``data/demo/amex_transactions.csv``: UK Amex CSV format (charges positive, payments/refunds negative)
"""

from __future__ import annotations

import argparse
import calendar
import csv
import json
import random
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "data" / "demo"


@dataclass(frozen=True)
class MerchantSpec:
    name: str
    min_gbp: float
    max_gbp: float
    spending_category: str


STARLING_GROCERIES = [
    MerchantSpec("ALDI UK", 22.0, 58.0, "GROCERIES"),
    MerchantSpec("LIDL GB", 18.0, 49.0, "GROCERIES"),
    MerchantSpec("TESCO EXPRESS", 6.5, 24.0, "GROCERIES"),
]

STARLING_TRANSPORT = [
    MerchantSpec("TFL TRAVEL CHARGE", 3.4, 12.8, "TRANSPORT"),
    MerchantSpec("NATIONAL RAIL", 14.0, 38.0, "TRANSPORT"),
]

STARLING_DINING = [
    MerchantSpec("GREGGS", 3.5, 8.5, "EATING_OUT"),
    MerchantSpec("PRET A MANGER", 4.5, 11.5, "EATING_OUT"),
    MerchantSpec("GAILS BAKERY", 5.0, 14.0, "EATING_OUT"),
]

STARLING_TRACK_GYM = [
    MerchantSpec("PUREGYM LTD", 34.99, 34.99, "FITNESS"),
]

STARLING_SUBSCRIPTIONS = [
    MerchantSpec("SPOTIFY UK", 11.99, 11.99, "SUBSCRIPTIONS"),
    MerchantSpec("ICLOUD APPLE.COM", 2.99, 2.99, "SUBSCRIPTIONS"),
]

AMEX_GROCERIES = [
    MerchantSpec("TESCO STORES 3142", 38.0, 86.0, "GROCERIES"),
    MerchantSpec("SAINSBURYS SUPERMARKET", 28.0, 74.0, "GROCERIES"),
    MerchantSpec("WAITROSE & PARTNERS", 22.0, 56.0, "GROCERIES"),
    MerchantSpec("M&S SIMPLY FOOD", 16.0, 44.0, "GROCERIES"),
]

AMEX_TRANSPORT = [
    MerchantSpec("TRAINLINE.COM", 18.0, 68.0, "TRANSPORT"),
    MerchantSpec("UBER TRIP LONDON", 9.5, 26.0, "TRANSPORT"),
    MerchantSpec("LNER TRAINS", 32.0, 79.0, "TRANSPORT"),
]

AMEX_DINING = [
    MerchantSpec("DISHOOM LONDON", 32.0, 68.0, "EATING_OUT"),
    MerchantSpec("NANDOS UK", 16.0, 34.0, "EATING_OUT"),
    MerchantSpec("WAGAMAMA", 18.0, 42.0, "EATING_OUT"),
    MerchantSpec("FRANCO MANCA", 15.0, 32.0, "EATING_OUT"),
    MerchantSpec("HONEST BURGERS", 14.0, 29.0, "EATING_OUT"),
]

AMEX_TRACK_GYM = [
    MerchantSpec("RUNTHROUGH TRACK NIGHT", 12.0, 24.0, "FITNESS"),
    MerchantSpec("BRITISH ATHLETICS TRACK PASS", 18.0, 28.0, "FITNESS"),
]

AMEX_SUBSCRIPTIONS = [
    MerchantSpec("NETFLIX.COM", 10.99, 10.99, "SUBSCRIPTIONS"),
    MerchantSpec("AMAZON PRIME UK", 8.99, 8.99, "SUBSCRIPTIONS"),
    MerchantSpec("CHATGPT PLUS OPENAI", 16.50, 16.50, "SUBSCRIPTIONS"),
]

AMEX_SHOPPING = [
    MerchantSpec("AMAZON.CO.UK", 14.0, 65.0, "SHOPPING"),
    MerchantSpec("BOOTS UK", 8.0, 32.0, "SHOPPING"),
    MerchantSpec("UNIQLO UK LONDON", 24.0, 69.0, "SHOPPING"),
    MerchantSpec("WATERSTONES", 10.0, 28.0, "SHOPPING"),
]


def _deterministic_uid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _iso_utc(tx_date: date, hour: int = 9, minute: int = 15) -> str:
    dt = datetime(tx_date.year, tx_date.month, tx_date.day, hour, minute, 0, tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _starling_item(
    rng: random.Random,
    tx_date: date,
    counter_party_name: str,
    amount_gbp: float,
    direction: str,
    source: str,
    reference: str,
    spending_category: str,
    hour: int = 9,
    minute: int = 15,
) -> dict[str, Any]:
    minor_units = int(round(abs(amount_gbp) * 100))
    return {
        "feed_item_uid": _deterministic_uid(rng),
        "transaction_time": _iso_utc(tx_date, hour=hour, minute=minute),
        "settlement_time": _iso_utc(tx_date, hour=min(hour + 1, 23), minute=minute),
        "counter_party_name": counter_party_name,
        "reference": reference,
        "source": source,
        "direction": direction,
        "amount_minor_units": minor_units,
        "currency": "GBP",
        "spending_category": spending_category,
        "status": "SETTLED",
    }


def _amex_row(tx_date: date, description: str, amount_gbp: float, category: str = "") -> dict[str, str]:
    """UK Amex CSV exports use DD/MM/YYYY, positive amounts for expenses, and an Amex Category column."""
    return {
        "Date": tx_date.strftime("%d/%m/%Y"),
        "Description": description,
        "Amount": f"{amount_gbp:.2f}",
        "Category": category,
    }


def generate_transactions(year: int = 2026, seed: int = 42) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    rng = random.Random(seed)
    starling_items: list[dict[str, Any]] = []
    amex_rows: list[dict[str, str]] = []

    # Carry prior month's Amex spend into next month's Direct Debit repayment
    prior_amex_statement_gbp = 640.50

    for month in range(1, 13):
        days_in_month = calendar.monthrange(year, month)[1]
        month_amex_charges = 0.0

        # ------------------------------------------------------------------
        # 1. Fixed monthly Starling income & housing/bills
        # ------------------------------------------------------------------
        salary_day = min(25, days_in_month)
        starling_items.append(
            _starling_item(
                rng,
                date(year, month, salary_day),
                "ACME TECH LTD PAYROLL",
                4250.00,
                "IN",
                "FASTER_PAYMENTS_IN",
                f"SALARY {year}-{month:02d}",
                "INCOME",
                hour=6,
                minute=0,
            )
        )

        # Annual performance bonus in March
        if month == 3:
            starling_items.append(
                _starling_item(
                    rng,
                    date(year, month, 25),
                    "ACME TECH LTD PAYROLL",
                    2500.00,
                    "IN",
                    "FASTER_PAYMENTS_IN",
                    "ANNUAL BONUS",
                    "INCOME",
                    hour=6,
                    minute=5,
                )
            )

        fixed_bills = [
            (1, "OPENRENT LANDLORD RENT", 1150.00, "STANDING_ORDER", "MONTHLY RENT", "BILLS_AND_SERVICES"),
            (1, "LONDON BOROUGH COUNCIL TAX", 145.00, "DIRECT_DEBIT", "COUNCIL TAX", "BILLS_AND_SERVICES"),
            (3, "OCTOPUS ENERGY", round(rng.uniform(86.0, 114.0), 2), "DIRECT_DEBIT", "OCTOPUS GAS ELEC", "BILLS_AND_SERVICES"),
            (4, "HYPEROPTIC BROADBAND", 32.00, "DIRECT_DEBIT", "BROADBAND", "BILLS_AND_SERVICES"),
            (5, "VOXI MOBILE", 15.00, "DIRECT_DEBIT", "MOBILE PLAN", "BILLS_AND_SERVICES"),
        ]
        for day, cp, amt, src, ref, cat in fixed_bills:
            starling_items.append(
                _starling_item(rng, date(year, month, day), cp, amt, "OUT", src, ref, cat, hour=8, minute=0)
            )

        # ------------------------------------------------------------------
        # 2. Starling transfers (excluded from active spending; tracked in
        #    fct_monthly_transfers & ISA/LISA tax-year allowance tracker)
        #    Dated on the 7th/8th so April transfers cleanly start FY 2026/27
        #    (UK tax year: 6 April - 5 April).
        # ------------------------------------------------------------------
        # Tembo Lifetime ISA contribution (£350/mo -> £3,150 across Apr-Dec)
        starling_items.append(
            _starling_item(
                rng,
                date(year, month, 7),
                "TEMBO MONEY LTD",
                350.00,
                "OUT",
                "FASTER_PAYMENTS_OUT",
                "TEMBO LISA DEPOSIT",
                "SAVING",
                hour=9,
                minute=0,
            )
        )

        # Trading 212 Cash ISA contribution (deposit-eligible)
        starling_items.append(
            _starling_item(
                rng,
                date(year, month, 8),
                "TRADING 212 UK LTD",
                600.00,
                "OUT",
                "FASTER_PAYMENTS_OUT",
                "T212 CASH ISA",
                "SAVING",
                hour=9,
                minute=10,
            )
        )

        # Trading 212 Stocks & Shares ISA contribution (long-term investing)
        starling_items.append(
            _starling_item(
                rng,
                date(year, month, 8),
                "TRADING 212 UK LTD",
                250.00,
                "OUT",
                "FASTER_PAYMENTS_OUT",
                "T212 STOCKS ISA",
                "INVESTMENTS",
                hour=9,
                minute=15,
            )
        )

        # Internal Starling Savings Space transfer (buffer / holiday / deposit)
        starling_items.append(
            _starling_item(
                rng,
                date(year, month, 26),
                "HOUSE DEPOSIT SPACE",
                250.00,
                "OUT",
                "INTERNAL_TRANSFER",
                "SAVINGS SPACE AUTO-SAVE",
                "SAVING",
                hour=10,
                minute=0,
            )
        )

        # Occasional transfer back from an internal Savings Space (quarterly)
        if month in (4, 8, 11):
            starling_items.append(
                _starling_item(
                    rng,
                    date(year, month, 14),
                    "EMERGENCY FUND SPACE",
                    100.00,
                    "IN",
                    "INTERNAL_TRANSFER",
                    "SPACE WITHDRAWAL",
                    "SAVING",
                    hour=11,
                    minute=30,
                )
            )

        # ------------------------------------------------------------------
        # 3. Everyday Starling active spending
        # ------------------------------------------------------------------
        for spec in STARLING_TRACK_GYM + STARLING_SUBSCRIPTIONS:
            day = rng.randint(2, 12)
            starling_items.append(
                _starling_item(
                    rng,
                    date(year, month, day),
                    spec.name,
                    spec.min_gbp,
                    "OUT",
                    "MASTER_CARD",
                    spec.name,
                    spec.spending_category,
                    hour=12,
                    minute=rng.randint(0, 59),
                )
            )

        # Groceries on Starling (3 trips/month)
        for _ in range(3):
            spec = rng.choice(STARLING_GROCERIES)
            day = rng.randint(1, days_in_month)
            amt = round(rng.uniform(spec.min_gbp, spec.max_gbp), 2)
            starling_items.append(
                _starling_item(
                    rng,
                    date(year, month, day),
                    spec.name,
                    amt,
                    "OUT",
                    "MASTER_CARD",
                    spec.name,
                    spec.spending_category,
                    hour=rng.randint(11, 20),
                    minute=rng.randint(0, 59),
                )
            )

        # Transport on Starling (6 TfL / rail taps per month)
        for _ in range(6):
            spec = rng.choice(STARLING_TRANSPORT)
            day = rng.randint(1, days_in_month)
            amt = round(rng.uniform(spec.min_gbp, spec.max_gbp), 2)
            starling_items.append(
                _starling_item(
                    rng,
                    date(year, month, day),
                    spec.name,
                    amt,
                    "OUT",
                    "MASTER_CARD",
                    spec.name,
                    spec.spending_category,
                    hour=rng.randint(7, 19),
                    minute=rng.randint(0, 59),
                )
            )

        # Quick lunches / coffee on Starling (4 per month)
        for _ in range(4):
            spec = rng.choice(STARLING_DINING)
            day = rng.randint(1, days_in_month)
            amt = round(rng.uniform(spec.min_gbp, spec.max_gbp), 2)
            starling_items.append(
                _starling_item(
                    rng,
                    date(year, month, day),
                    spec.name,
                    amt,
                    "OUT",
                    "MASTER_CARD",
                    spec.name,
                    spec.spending_category,
                    hour=rng.randint(8, 15),
                    minute=rng.randint(0, 59),
                )
            )

        # ------------------------------------------------------------------
        # 4. Everyday Amex active spending (POSITIVE amounts in raw CSV)
        # ------------------------------------------------------------------
        for spec in AMEX_SUBSCRIPTIONS:
            day = rng.randint(3, 15)
            amex_rows.append(_amex_row(date(year, month, day), spec.name, spec.min_gbp, "Communications-Internet Communication"))
            month_amex_charges += spec.min_gbp

        # Weekly supermarket runs on Amex (4 per month)
        for _ in range(4):
            spec = rng.choice(AMEX_GROCERIES)
            day = rng.randint(1, days_in_month)
            amt = round(rng.uniform(spec.min_gbp, spec.max_gbp), 2)
            amex_rows.append(_amex_row(date(year, month, day), spec.name, amt, "General Purchases-Groceries"))
            month_amex_charges += amt

        # Supermarket petrol station using same merchant name as supermarket (disambiguated via Amex Category)
        fuel_amt = round(rng.uniform(48.0, 68.0), 2)
        amex_rows.append(_amex_row(date(year, month, rng.randint(10, 22)), "SAINSBURYS SUPERMARKET", fuel_amt, "General Purchases-Fuel"))
        month_amex_charges += fuel_amt

        # Dining out on Amex (4 per month)
        for _ in range(4):
            spec = rng.choice(AMEX_DINING)
            day = rng.randint(1, days_in_month)
            amt = round(rng.uniform(spec.min_gbp, spec.max_gbp), 2)
            amex_rows.append(_amex_row(date(year, month, day), spec.name, amt, "Entertainment-Restaurants"))
            month_amex_charges += amt

        # Transport on Amex (2 intercity / Uber trips per month)
        for _ in range(2):
            spec = rng.choice(AMEX_TRANSPORT)
            day = rng.randint(1, days_in_month)
            amt = round(rng.uniform(spec.min_gbp, spec.max_gbp), 2)
            amex_rows.append(_amex_row(date(year, month, day), spec.name, amt, "Travel-Other Travel"))
            month_amex_charges += amt

        # Track / athletics sessions on Amex (1-2 per month)
        for _ in range(rng.randint(1, 2)):
            spec = rng.choice(AMEX_TRACK_GYM)
            day = rng.randint(1, days_in_month)
            amt = round(rng.uniform(spec.min_gbp, spec.max_gbp), 2)
            amex_rows.append(_amex_row(date(year, month, day), spec.name, amt, "Entertainment-Other Entertainment"))
            month_amex_charges += amt

        # Shopping on Amex (2 per month)
        for _ in range(2):
            spec = rng.choice(AMEX_SHOPPING)
            day = rng.randint(1, days_in_month)
            amt = round(rng.uniform(spec.min_gbp, spec.max_gbp), 2)
            amex_rows.append(_amex_row(date(year, month, day), spec.name, amt, "General Purchases-Online Purchases"))
            month_amex_charges += amt

        # Occasional merchant refund on Amex (NEGATIVE in raw CSV -> POSITIVE after sign flip)
        if month in (2, 6, 10):
            refund_amt = round(rng.uniform(18.0, 42.0), 2)
            amex_rows.append(_amex_row(date(year, month, 21), "UNIQLO UK LONDON REFUND", -refund_amt, "General Purchases-Department Stores"))
            month_amex_charges -= refund_amt

        # ------------------------------------------------------------------
        # 5. Amex monthly bill repayment (Starling OUT + Amex payment credit)
        # ------------------------------------------------------------------
        repayment_amt = round(prior_amex_statement_gbp, 2)
        repayment_date = date(year, month, 18)

        starling_items.append(
            _starling_item(
                rng,
                repayment_date,
                "AMERICAN EXPRESS",
                repayment_amt,
                "OUT",
                "DIRECT_DEBIT",
                "AMEX EPAYMENT",
                "PAYMENTS",
                hour=7,
                minute=30,
            )
        )
        amex_rows.append(_amex_row(repayment_date, "PAYMENT RECEIVED - THANK YOU", -repayment_amt))

        prior_amex_statement_gbp = round(month_amex_charges, 2)

    # Sort chronologically for readability
    starling_items.sort(key=lambda item: item["transaction_time"])
    amex_rows.sort(key=lambda row: datetime.strptime(row["Date"], "%d/%m/%Y"))
    return starling_items, amex_rows


def write_outputs(output_dir: Path, year: int = 2026, seed: int = 42) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    starling_items, amex_rows = generate_transactions(year=year, seed=seed)

    starling_path = output_dir / "starling_transactions.json"
    with starling_path.open("w", encoding="utf-8") as fh:
        json.dump(starling_items, fh, indent=2)

    amex_path = output_dir / "amex_transactions.csv"
    with amex_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["Date", "Description", "Amount", "Category"])
        writer.writeheader()
        writer.writerows(amex_rows)

    print(f"Generated {len(starling_items)} Starling transactions -> {starling_path}")
    print(f"Generated {len(amex_rows)} Amex transactions -> {amex_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate 12 months of synthetic UK Starling and Amex demo transactions."
    )
    parser.add_argument("--year", type=int, default=2026, help="Calendar year to simulate (default: 2026)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for reproducibility (default: 42)")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Destination folder for demo files (default: data/demo)",
    )
    args = parser.parse_args()
    write_outputs(output_dir=args.output_dir, year=args.year, seed=args.seed)


if __name__ == "__main__":
    main()
