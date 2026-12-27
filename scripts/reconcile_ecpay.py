"""Run the daily ECPay reconciliation from an imported or stage-downloaded CSV."""
from __future__ import annotations

import argparse
from datetime import date, timedelta
from pathlib import Path

from sqlmodel import Session, select

from twpay_checkout.config import Settings
from twpay_checkout.db import build_engine, init_db
from twpay_checkout.gateways.ecpay import EcpayGateway
from twpay_checkout.models import ReconciliationAudit, ReconciliationItem, ReconciliationResult
from twpay_checkout.services.operations import (
    build_reconciliation_request,
    post_form,
    reconcile_csv,
)
from twpay_checkout.services.reconciliation import taipei_today


def _args() -> argparse.Namespace:
    yesterday = taipei_today() - timedelta(days=1)
    parser = argparse.ArgumentParser(
        description="Import ECPay CSV V3 and persist a reconciliation report."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path, help="Existing UTF-8 ECPay CSV V3")
    source.add_argument(
        "--download-stage",
        action="store_true",
        help="Download from ECPay stage (not live-tested; if an IP limit is set, allow this host)",
    )
    parser.add_argument(
        "--date-basis", choices=("paid", "created"), default="paid",
        help="Select payment date (default) or creation date for a local file.",
    )
    parser.add_argument("--begin", type=date.fromisoformat, default=yesterday)
    parser.add_argument("--end", type=date.fromisoformat, default=yesterday)
    return parser.parse_args()


def main() -> int:
    args = _args()
    if args.begin > args.end:
        raise SystemExit("--begin must be <= --end")
    if args.download_stage and args.date_basis != "paid":
        raise SystemExit("--download-stage requires --date-basis paid (DateType=2)")
    settings = Settings()
    engine = build_engine(settings.database_url)
    init_db(engine)
    if args.file:
        try:
            csv_text = args.file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            print(f"status=failed error={type(exc).__name__}")
            return 1
        source_name = args.file.name
    else:
        gateway = EcpayGateway(settings)
        request = build_reconciliation_request(
            gateway, period_start=args.begin, period_end=args.end
        )
        csv_text = post_form(request.action_url, request.fields)
        source_name = f"ecpay-stage-{args.begin}-{args.end}.csv"

    with Session(engine) as session:
        run = reconcile_csv(
            session,
            csv_text=csv_text,
            source_name=source_name,
            period_start=args.begin,
            period_end=args.end,
            date_basis=args.date_basis,
        )
        summary = f"run={run.id} status={run.status.value} basis={args.date_basis}"
        if run.status.value != "completed":
            print(f"{summary} error={run.error_message}")
            return 1
        audit = session.get(ReconciliationAudit, run.id)
        assert audit is not None
        print(
            f"{summary} raw={audit.raw_rows} unique={run.gateway_rows} "
            f"duplicates={audit.duplicate_rows} invalid={audit.invalid_rows} "
            f"local={run.local_rows} matched={run.matched_rows} differences={run.difference_rows}"
        )
        print("scope=orders_and_first_charge_only")
        if not audit.raw_rows and not run.difference_rows:
            print("no comparable records")
        for note in audit.notes.splitlines():
            print(f"audit={note!a}")
        if run.difference_rows:
            differences = select(ReconciliationItem).where(
                ReconciliationItem.run_id == run.id,
                ReconciliationItem.result != ReconciliationResult.MATCHED,
            ).order_by(ReconciliationItem.order_no)
            for item in session.exec(differences):
                print(f"order={item.order_no!a} result={item.result.value}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
