"""Record approved non-gateway expenses in the private H322 budget journal."""

import argparse
from datetime import datetime
from pathlib import Path

from .gateway import Budget, BudgetLimit, PRODUCT_EXPENSE_CAPS
from .storage import Journal


def campaign_timestamp(value):
    try:
        if value.endswith("Z"):
            return datetime.fromisoformat(value).timestamp()
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Use an ISO 8601 UTC timestamp ending in Z")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    reserve = commands.add_parser("reserve")
    reserve.add_argument("expense_id")
    reserve.add_argument("category", choices=PRODUCT_EXPENSE_CAPS)
    reserve.add_argument("usd_micros", type=int)
    reserve.add_argument("--campaign-start", type=campaign_timestamp, metavar="UTC")
    settle = commands.add_parser("settle")
    settle.add_argument("expense_id")
    settle.add_argument("usd_micros", type=int)
    release = commands.add_parser("release-stopped-round", help="Release a hold after confirming its runner has stopped")
    release.add_argument("run_id")
    args = parser.parse_args()
    if not args.journal.is_file() or args.journal.stat().st_mode & 0o077:
        parser.error("Use an existing owner-only H322 journal")
    budget = Budget(Journal(args.journal))
    try:
        if args.action == "reserve":
            budget.reserve_product_expense(args.expense_id, args.category, args.usd_micros,
                                           campaign_start=args.campaign_start)
        elif args.action == "settle":
            budget.settle_product_expense(args.expense_id, args.usd_micros)
        else:
            budget.release_product_round(args.run_id)
    except (BudgetLimit, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
