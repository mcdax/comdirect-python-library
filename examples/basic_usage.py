#!/usr/bin/env python3
"""Basic usage example for the comdirect API client.

Shows the recommended lifecycle:

1. Client with token persistence (the TAN is only needed on the first run)
2. Login via push-TAN when no usable tokens are stored
3. Account balances (account numbers are masked in the output)
4. Every booked transaction of one account via ``fetch_all_booked_transactions``
5. Optional JSON export — only with ``--export PATH``; the file is created
   with mode 0600 and never overwrites an existing file

Credentials come from the environment (see ``.env.example``)::

    COMDIRECT_CLIENT_ID=... COMDIRECT_CLIENT_SECRET=... \\
    COMDIRECT_USERNAME=... COMDIRECT_PASSWORD=... \\
    python examples/basic_usage.py [--export transactions.json]

The output contains amounts and booking texts. Treat it as confidential.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Optional

from comdirect_client import ComdirectAPIError, ComdirectClient, Transaction

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs every request URL (including account ids) at INFO level.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("example")

REQUIRED_ENV = [
    "COMDIRECT_CLIENT_ID",
    "COMDIRECT_CLIENT_SECRET",
    "COMDIRECT_USERNAME",
    "COMDIRECT_PASSWORD",
]


def masked(value: str) -> str:
    """Show only the last four characters of an identifier."""
    return f"…{value[-4:]}" if len(value) > 4 else "…"


def export_transactions(transactions: list[Transaction], path: Path) -> None:
    """Write transactions as JSON to a new file with mode 0600."""
    rows: list[dict[str, Any]] = [
        {
            "bookingDate": tx.bookingDate.isoformat() if tx.bookingDate else None,
            "valutaDate": tx.valutaDate,
            "amount": str(tx.amount.value) if tx.amount else None,
            "currency": tx.amount.unit if tx.amount else None,
            "type": tx.transactionType.key if tx.transactionType else None,
            "text": tx.remittance_lines,
        }
        for tx in transactions
    ]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)
    logger.info("Exported %d transactions to %s (mode 0600)", len(rows), path)


def on_reauth(reason: str) -> None:
    logger.warning("Re-authentication required (%s) — run the example again", reason)


async def main(export_path: Optional[Path]) -> int:
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        logger.error("Missing environment variables: %s", ", ".join(missing))
        return 2

    token_dir = Path.home() / ".config" / "comdirect-client"
    token_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    async with ComdirectClient(
        client_id=os.environ["COMDIRECT_CLIENT_ID"],
        client_secret=os.environ["COMDIRECT_CLIENT_SECRET"],
        username=os.environ["COMDIRECT_USERNAME"],
        password=os.environ["COMDIRECT_PASSWORD"],
        reauth_callback=on_reauth,
        token_storage_path=str(token_dir / "tokens.json"),
    ) as client:
        if client.is_authenticated():
            logger.info("Using stored tokens")
        else:
            logger.info("No usable tokens — approve the push-TAN on your phone")
            await client.authenticate()

        balances = await client.get_account_balances()
        for b in balances:
            kind = b.account.accountType.key if b.account else "?"
            logger.info(
                "Account %s (%s): %s %s",
                masked(b.accountId),
                kind,
                b.balance.value,
                b.balance.unit,
            )
        if not balances:
            return 0

        account_id = balances[0].accountId
        transactions = await client.fetch_all_booked_transactions(
            account_id, min_booking_date="2020-01-01"
        )
        logger.info("Account %s: %d booked transactions", masked(account_id), len(transactions))
        for tx in transactions[:5]:
            amount = f"{tx.amount.value} {tx.amount.unit}" if tx.amount else "n/a"
            logger.info(
                "  %s %15s  %s", tx.bookingDate, amount, " / ".join(tx.remittance_lines[:1])
            )

        if export_path is not None:
            export_transactions(transactions, export_path)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--export",
        type=Path,
        metavar="PATH",
        help="write all booked transactions of the first account to a new JSON file (0600)",
    )
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(main(args.export)))
    except ComdirectAPIError as e:
        logger.error("comdirect API error: %s", e)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
