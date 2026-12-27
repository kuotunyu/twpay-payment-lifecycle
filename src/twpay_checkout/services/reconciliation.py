"""Reconcile ECPay CSV records without changing orders or earlier reports."""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timedelta, timezone
from typing import Literal, NamedTuple

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from ..models import (
    GatewayName,
    Order,
    OrderStatus,
    ReconciliationAudit,
    ReconciliationItem,
    ReconciliationResult as Result,
    ReconciliationRun,
    ReconciliationStatus,
)

TAIPEI = timezone(timedelta(hours=8))


def taipei_today() -> date:
    return datetime.now(TAIPEI).date()


DateBasis = Literal["paid", "created"]
_COLUMNS = {
    "order": ("MerchantTradeNo", "特店交易編號", "廠商訂單編號", "特店訂單編號"),
    "trade": ("TradeNo", "綠界訂單編號", "綠界交易序號", "綠界交易編號", "交易編號"),
    "amount": ("TradeAmt", "交易金額", "訂單金額", "金額"),
    "status": ("PaymentStatus", "付款狀態", "付款結果", "交易狀態"),
    "paid": ("PaymentDate", "付款日期"),
    "created": ("TradeDate", "訂單日期", "交易日期"),
    "refund": ("RefundAmt", "退款金額"),
    "refund_date": ("RefundDate", "退款日期"),
}
_PAID = {"1", "paid", "success", "已付款", "付款成功", "交易成功"}
_UNPAID = {"0", "unpaid", "pending", "未付款", "待付款"}


class _Row(NamedTuple):
    trade: str
    amount: int | None
    status: str
    invalid_amount: str | None
    source_date: str | None
    refund: str
    refund_date: str

    @property
    def needs_refund_review(self) -> bool:
        return bool(self.refund_date) or self.refund not in {"", "0"}


def _source_day(value: str) -> date | None:
    # Only convert timestamps with an explicit offset.
    if not re.fullmatch(
        r"[0-9]{4}([-/])[0-9]{2}\1[0-9]{2}"
        r"(?:[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?",
        value,
    ):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("/", "-"))
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(TAIPEI)
    except (ValueError, OverflowError):
        return None
    return stamp.date()


def _amount(text: str) -> int | None:
    if not re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+", text):
        return None
    digits = text.replace(",", "")
    if len(digits) > 19:
        return None
    value = int(digits)
    return value if 0 < value < 2**63 else None


def _parse(text: str, basis: DateBasis) -> dict[str, list[tuple[int, _Row]]]:
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")), strict=True)
    header = [name.strip() for name in next(reader, [])]
    columns: dict[str, int] = {}
    for key, aliases in _COLUMNS.items():
        indices = [i for i, name in enumerate(header) if name in aliases]
        if not indices and key not in {"order", "amount", "status"}:
            continue
        if len(indices) != 1:
            raise ValueError(f"CSV 必須有且只有一個 {aliases[0]} 欄位")
        columns[key] = indices[0]

    groups: dict[str, list[tuple[int, _Row]]] = {}
    for record in reader:
        if not record:
            continue
        if len(record) != len(header):
            raise ValueError(f"CSV 第 {reader.line_num} 行欄數不符")
        values = {key: record[i].strip() for key, i in columns.items()}
        if not values["order"]:
            raise ValueError(f"CSV 第 {reader.line_num} 行缺少訂單編號")
        amount = _amount(values["amount"])
        row = _Row(
            values.get("trade", ""), amount, values["status"],
            values["amount"] if amount is None else None,
            values.get(basis), values.get("refund", ""), values.get("refund_date", ""),
        )
        groups.setdefault(values["order"], []).append((reader.line_num, row))
    return groups


def _local_orders(
    session: Session, numbers: set[str], start: date, end: date, basis: DateBasis
) -> dict[str, Order]:
    """Include the expected population and any CSV references outside it."""
    lower = datetime.combine(start, datetime.min.time())
    upper = datetime.combine(end, datetime.max.time())
    created = (Order.created_at >= lower) & (Order.created_at <= upper)
    window = created
    if basis == "paid":
        # Retain undated orders here so normal exclusions can be counted separately.
        window = ((Order.paid_at >= lower) & (Order.paid_at <= upper)) | (
            Order.paid_at.is_(None) & created
        )
    query = select(Order).where(Order.gateway == GatewayName.ECPAY)
    local = {o.order_no: o for o in session.exec(query.where(window))}
    remaining = sorted(numbers - local.keys())
    # Stay under the SQLite bind limit for large imports.
    for i in range(0, len(remaining), 500):
        batch = query.where(Order.order_no.in_(remaining[i:i + 500]))
        local.update((o.order_no, o) for o in session.exec(batch))
    return local


def _compare(
    order: Order | None, row: _Row | None, start: date, end: date, basis: DateBasis
) -> Result:
    if order is None:
        return Result.MISSING_LOCAL
    timestamp = order.paid_at if basis == "paid" else order.created_at
    if timestamp is not None and not start <= timestamp.date() <= end:
        return Result.OUTSIDE_PERIOD
    paid = order.status == OrderStatus.PAID
    if row is not None:
        if row.amount is None:
            return Result.INVALID_AMOUNT
        if row.amount != order.amount:
            return Result.AMOUNT_MISMATCH
        if not paid and (
            order.status not in (OrderStatus.PENDING, OrderStatus.AWAITING_PAYMENT)
            or order.paid_at is not None
        ):
            return Result.STATUS_MISMATCH
        if row.status.lower() not in (_PAID if paid else _UNPAID):
            return Result.STATUS_MISMATCH
        if row.needs_refund_review:
            return Result.REFUND_REVIEW
        if row.trade and order.gateway_trade_no and row.trade != order.gateway_trade_no:
            return Result.TRADE_NO_MISMATCH
    if basis == "paid":
        if not paid:
            return Result.UNPAID
        if timestamp is None:
            return Result.UNKNOWN_PAYMENT_DATE
    if row is None:
        return Result.MISSING_GATEWAY
    if paid and not (row.trade and (order.gateway_trade_no or "").strip()):
        return Result.UNVERIFIED_TRADE
    if row.source_date is not None and (timestamp is None or _source_day(row.source_date) != timestamp.date()):
        return Result.DATE_MISMATCH
    return Result.MATCHED


def _add_items(
    session: Session, run: ReconciliationRun, audit: ReconciliationAudit,
    groups: dict[str, list[tuple[int, _Row]]], basis: DateBasis,
) -> None:
    period_start, period_end = run.period_start, run.period_end
    local = _local_orders(session, set(groups), period_start, period_end, basis)
    notes: list[str] = []
    if basis == "paid":
        # Keep all source references, even for unpaid orders or missing timestamps.
        excluded = [
            key for key, order in local.items()
            if key not in groups and order.paid_at is None and order.status != OrderStatus.PAID
        ]
        for key in excluded:
            del local[key]
        if excluded:
            notes.append(f"本期建單、未付款排除 {len(excluded)} 筆")

    owners: dict[str, set[str]] = {}
    for number, rows in groups.items():
        for _, entry in rows:
            if entry.trade:
                owners.setdefault(entry.trade, set()).add(number)
    for number, order in local.items():
        if order.gateway_trade_no:
            owners.setdefault(order.gateway_trade_no, set()).add(number)
    shared = {trade for trade, numbers in owners.items() if len(numbers) > 1}
    run.gateway_rows = len(groups)
    run.local_rows = len(local)
    audit.raw_rows = sum(len(rows) for rows in groups.values())
    audit.duplicate_rows = audit.raw_rows - run.gateway_rows
    for number in sorted(groups.keys() | local.keys()):
        order = local.get(number)
        rows = groups.get(number, [])
        variants = {row for _, row in rows}
        row = next(iter(variants)) if len(variants) == 1 else None
        if len(variants) > 1:
            result = Result.CONFLICTING_ROWS
        else:
            result = _compare(order, row, period_start, period_end, basis)
            if result == Result.MATCHED and row and row.trade in shared:
                result = Result.SHARED_TRADE
            elif result == Result.MATCHED and len(rows) > 1:
                result = Result.DUPLICATE_ROWS

        for line, entry in rows:
            invalid = entry.amount is None or entry.status.lower() not in (_PAID | _UNPAID)
            if invalid:
                audit.invalid_rows += 1
            if result != Result.MATCHED:
                shown_amount = entry.amount if entry.amount is not None else f"無效 {entry.invalid_amount!r}"
                notes.append(
                    f"第 {line} 行 · {number} · TradeNo={entry.trade or '—'} · "
                    f"金額={shown_amount} · 狀態={entry.status or '空白'}"
                    + (" · 交易號跨單" if entry.trade in shared else "")
                    + (f" · 日期={entry.source_date or '空白'}" if entry.source_date is not None else "")
                    + (f" · 退款待查={entry.refund} {entry.refund_date}" if entry.needs_refund_review else "")
                )
        if result == Result.MATCHED:
            run.matched_rows += 1
        else:
            run.difference_rows += 1
        session.add(ReconciliationItem(
            run_id=audit.run_id,
            order_no=number,
            gateway_trade_no=(row.trade or None) if row else (
                order.gateway_trade_no if order and not rows else None
            ),
            local_amount=order.amount if order else None,
            gateway_amount=row.amount if row else None,
            local_status=order.status.value if order else None,
            gateway_status=row.status if row else None,
            result=result,
        ))
    audit.notes = "\n".join(notes)


def reconcile_csv(
    session: Session,
    *,
    csv_text: str,
    source_name: str,
    period_start: date,
    period_end: date,
    date_basis: DateBasis = "paid",
) -> ReconciliationRun:
    """Persist one result per order and separate source counts for each import."""
    groups: dict[str, list[tuple[int, _Row]]] = {}

    def persist(error: str = "") -> ReconciliationRun:
        run = ReconciliationRun(
            period_start=period_start,
            period_end=period_end,
            source_name=source_name[:255] or "uploaded.csv",
            status=ReconciliationStatus.FAILED if error else ReconciliationStatus.COMPLETED,
            error_message=error,
        )
        session.add(run)
        session.flush()
        assert run.id is not None
        audit = ReconciliationAudit(run_id=run.id, date_basis=date_basis)
        if not error:
            _add_items(session, run, audit, groups, date_basis)
        session.add(audit)
        session.commit()
        return run

    try:
        if date_basis not in ("paid", "created") or period_start > period_end:
            raise ValueError("對帳日期基準或期間無效")
        groups = _parse(csv_text, date_basis)
    except (ValueError, csv.Error) as exc:
        run = persist(str(exc))
    else:
        try:
            run = persist()
        except SQLAlchemyError:
            session.rollback()
            run = persist("對帳資料寫入失敗，已回滾本批明細")
    session.refresh(run)
    return run
