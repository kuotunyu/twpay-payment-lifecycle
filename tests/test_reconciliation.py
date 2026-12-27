"""Offline reconciliation regressions. No gateway transport or file-backed DB."""
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine, select

from twpay_checkout.db import init_db
from twpay_checkout.models import (
    GatewayName,
    Order,
    OrderStatus,
    PaymentMethod,
    ReconciliationAudit,
    ReconciliationItem,
    ReconciliationRun,
    ReconciliationStatus,
)
from twpay_checkout.services.operations import reconcile_csv

DAY = date(2030, 1, 8)
HEADER = "MerchantTradeNo,TradeNo,TradeAmt,PaymentStatus\n"
PAID = "T1,GW1,450,1\n"


@pytest.fixture()
def db(app):
    with Session(app.state.engine) as session:
        yield session


def add_order(db, no="T1", *, created=8, paid=8, status=OrderStatus.PAID,
              gateway=GatewayName.ECPAY, trade="GW1"):
    order = Order(
        order_no=no, product_id=1, amount=450, status=status,
        gateway=gateway, payment_method=PaymentMethod.CREDIT_CARD,
        gateway_trade_no=trade, created_at=datetime(2030, 1, created),
        paid_at=datetime(2030, 1, paid) if paid else None,
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    return order


def report(db, text, **options):
    run = reconcile_csv(
        db, csv_text=text, period_start=DAY, period_end=DAY,
        source_name="demo.csv", **options,
    )
    items = db.exec(
        select(ReconciliationItem).where(ReconciliationItem.run_id == run.id)
    ).all()
    return run, {item.order_no: item.result.value for item in items}


@pytest.mark.parametrize("different", [
    "T1,GW1,900,1\n", "T1,GW1,450,0\n", "T1,GW2,450,1\n",
])
def test_conflicting_rows_never_reconcile_by_order(db, different):
    order = add_order(db)
    before = order.model_dump()
    for rows in [different + PAID, PAID + different]:
        run, results = report(db, HEADER + rows)
        assert results == {"T1": "conflicting_rows"}
        assert (run.matched_rows, run.difference_rows, run.gateway_rows) == (0, 1, 1)
        item = db.exec(
            select(ReconciliationItem).where(ReconciliationItem.run_id == run.id)
        ).one()
        assert item.gateway_trade_no is item.gateway_amount is item.gateway_status is None
        db.refresh(order)
        assert order.model_dump() == before
    assert len(db.exec(select(ReconciliationRun)).all()) == 2


def test_identical_duplicate_is_visible_and_does_not_override_other_orders(db):
    add_order(db)
    add_order(db, "T2", trade="GW2")
    run, results = report(db, HEADER + PAID * 3 + "T2,GW2,450,1\n")
    assert results == {"T1": "duplicate_rows", "T2": "matched"}
    assert (run.gateway_rows, run.matched_rows, run.difference_rows) == (2, 1, 1)


@pytest.mark.parametrize("body, expected", [
    ("T1,GW2,450,1\n", "trade_no_mismatch"),
    ('T1,GW1,"4,50",1\n', "invalid_amount"),
    ("T1,GW1,450.00,1\n", "invalid_amount"),
    ("T1,GW1,0,1\n", "invalid_amount"),
    ("T1,GW1,900,1\n", "amount_mismatch"),
])
def test_single_row_must_agree_with_local_trade(db, body, expected):
    add_order(db)
    _, results = report(db, HEADER + body)
    assert results == {"T1": expected}


@pytest.mark.parametrize("text", [
    "Error: no data\n", "MerchantTradeNo,TradeAmt\nT1,450\n",
    HEADER + PAID + ",GW1,900,1\n", HEADER + "T1,GW1,450,1,extra\n",
    HEADER + "T1,GW1,450\n", HEADER + 'T1,GW1,450,"1\n',
    "MerchantTradeNo,TradeAmt,TradeAmt,PaymentStatus\nT1,900,450,1\n",
    "MerchantTradeNo,TradeAmt,交易金額,PaymentStatus\nT1,900,450,1\n",
])
def test_invalid_file_cannot_produce_a_partial_or_empty_completed_report(db, text):
    add_order(db)
    run, results = report(db, text)
    assert run.status.value == "failed"
    assert run.error_message and not results
    assert len(db.exec(select(ReconciliationRun)).all()) == 1


def test_paid_window_includes_previous_day_and_uses_both_day_boundaries(db):
    add_order(db, created=7)
    order = add_order(db, "T2", created=7, trade="GW2")
    order.paid_at = datetime(2030, 1, 8, 23, 59, 59, 999999)
    db.add(order)
    db.commit()
    add_order(db, "T3", paid=9)
    add_order(db, "T4", gateway=GatewayName.NEWEBPAY)
    run, results = report(db, HEADER + PAID)
    assert results == {"T1": "matched", "T2": "missing_gateway"}
    assert run.local_rows == 2
    _, results = report(db, HEADER)
    assert results == {"T1": "missing_gateway", "T2": "missing_gateway"}


def test_existing_order_outside_period_is_never_missing_or_matched(db):
    add_order(db, paid=9)
    _, results = report(db, HEADER + PAID)
    assert results == {"T1": "outside_period"}
    _, results = report(db, HEADER + PAID, date_basis="created")
    assert results == {"T1": "matched"}


def test_payment_window_exposes_pending_and_missing_timestamps(db):
    add_order(db, created=7, paid=None, status=OrderStatus.PENDING)
    add_order(db, "T2", paid=None, status=OrderStatus.AWAITING_PAYMENT, trade=None)
    add_order(db, "T3", paid=None, trade="GW3")
    _, results = report(db, HEADER + PAID + "T2,,450,0\nT3,GW3,450,1\n")
    assert results == {"T1": "status_mismatch", "T2": "unpaid", "T3": "unknown_payment_date"}


def test_created_window_only_matches_recognized_unpaid_statuses(db):
    add_order(db, paid=None, status=OrderStatus.PENDING)
    for status, expected in [("ZZZ", "status_mismatch"), ("0", "matched")]:
        _, results = report(db, HEADER + f"T1,GW1,450,{status}\n", date_basis="created")
        assert results == {"T1": expected}


def test_legacy_report_and_new_upload_counts_remain_visible(client, db):
    db.add(ReconciliationRun(
        period_start=DAY, period_end=DAY, source_name="legacy.csv",
        status=ReconciliationStatus.COMPLETED, gateway_rows=1, matched_rows=1,
    ))
    db.commit()
    add_order(db, created=7)
    response = client.post(
        "/admin/reconciliation",
        data={"period_start": str(DAY), "period_end": str(DAY), "date_basis": "paid"},
        files={"report": ("new.csv", (HEADER + PAID + "T1,GW2,900,1\n").encode(), "text/csv")},
    )
    assert response.status_code == 200
    assert "legacy.csv" in response.text and "舊報告" in response.text
    assert "conflicting_rows" in response.text
    assert "待查" in response.text and "續扣" in response.text
    for evidence in ["付款日", "原始列 2", "唯一單號 1", "重複列 1", "GW1", "GW2", "900"]:
        assert evidence in response.text


def test_cli_file_and_download_use_same_offline_report(app, db, monkeypatch, capsys, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import reconcile_ecpay as cli

    add_order(db, created=7)
    sample = tmp_path / "demo.csv"
    sample.write_text(HEADER + PAID, encoding="utf-8")
    monkeypatch.setattr(cli, "Settings", lambda: app.state.settings)
    monkeypatch.setattr(cli, "build_engine", lambda _: app.state.engine)

    def transport(url, fields):
        assert fields["DateType"] == "2"
        return HEADER + PAID

    monkeypatch.setattr(cli, "post_form", transport)
    for source in [["--file", str(sample)], ["--download-stage"]]:
        monkeypatch.setattr("sys.argv", ["cli", "--begin", str(DAY), "--end", str(DAY), *source])
        assert cli.main() == 0
        out = capsys.readouterr().out
        assert "basis=paid" in out and "matched=1 differences=0" in out
        assert "raw=1 unique=1 duplicates=0" in out
    monkeypatch.setattr("sys.argv", ["cli", "--download-stage", "--date-basis", "created"])
    with pytest.raises(SystemExit):
        cli.main()

    sample.write_text(HEADER + PAID + "T1,GW2,900,1\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", [
        "cli", "--begin", str(DAY), "--end", str(DAY),
        "--date-basis", "created", "--file", str(sample),
    ])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "basis=created raw=2 unique=1 duplicates=1" in out
    assert "T1" in out and "conflicting_rows" in out
    assert "audit=" in out and "GW2" in out and "scope=orders_and_first_charge_only" in out
    sample.write_text("unrecognized report\n", encoding="utf-8")
    assert cli.main() == 1
    assert "status=failed" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["cli", "--file", str(tmp_path / "absent.csv")])
    assert cli.main() == 1
    assert "error=FileNotFoundError" in capsys.readouterr().out


def test_failed_write_rolls_back_partial_items_and_keeps_prior_run(db, monkeypatch):
    add_order(db)
    prior, _ = report(db, HEADER + PAID)
    prior_id = prior.id
    commit = db.commit

    def fail_once():
        monkeypatch.setattr(db, "commit", commit)
        db.flush()
        raise OperationalError("private sql", {}, RuntimeError("private error"))

    monkeypatch.setattr(db, "commit", fail_once)
    failed, results = report(db, HEADER + PAID * 2)
    assert failed.status.value == "failed" and not results
    assert failed.error_message and "private" not in failed.error_message
    assert db.exec(select(ReconciliationItem)).one().run_id == prior_id
    assert db.get(ReconciliationAudit, prior_id).raw_rows == 1


def test_bom_aliases_allow_missing_trade_column_but_require_review(db):
    order = add_order(db)
    order.amount = 1450
    db.add(order)
    db.commit()
    text = '\ufeff廠商訂單編號,交易金額,付款狀態\r\nT1,"1,450",已付款\r\n'
    run, results = report(db, text)
    assert results == {"T1": "unverified_trade"}
    audit = db.get(ReconciliationAudit, run.id)
    assert (audit.invalid_rows, audit.raw_rows) == (0, 1)


def test_invalid_and_duplicate_counts_are_independent(db):
    add_order(db)
    run, results = report(db, HEADER + PAID * 2 + "T1,GW1,450,ZZZ\n")
    assert results == {"T1": "conflicting_rows"}
    audit = db.get(ReconciliationAudit, run.id)
    assert (audit.raw_rows, audit.duplicate_rows, audit.invalid_rows) == (3, 2, 1)
    assert all(f"第 {i} 行" in audit.notes for i in (2, 3, 4))


def test_upgrade_adds_metadata_without_rewriting_old_sqlite_reports():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("""
            CREATE TABLE reconciliation_run (
                id INTEGER PRIMARY KEY, period_start DATE, period_end DATE, source_name TEXT,
                status VARCHAR(9), gateway_rows INTEGER, local_rows INTEGER, matched_rows INTEGER,
                difference_rows INTEGER, error_message TEXT, created_at DATETIME
            )
        """)
        conn.exec_driver_sql("""
            CREATE TABLE reconciliation_item (
                id INTEGER PRIMARY KEY, run_id INTEGER, order_no TEXT, gateway_trade_no TEXT,
                local_amount INTEGER, gateway_amount INTEGER, local_status TEXT,
                gateway_status TEXT, result VARCHAR(15), UNIQUE (run_id, order_no)
            )
        """)
        conn.exec_driver_sql("""
            INSERT INTO reconciliation_run VALUES
            (1, '2030-01-08', '2030-01-08', 'old.csv', 'completed', 1, 1, 1, 0, '', '2030-01-09 00:00:00')
        """)
        conn.exec_driver_sql("""
            INSERT INTO reconciliation_item VALUES (1, 1, 'T1', 'GW1', 450, 450, 'paid', '1', 'matched')
        """)
    init_db(engine)
    with Session(engine) as session:
        add_order(session)
        current, results = report(session, HEADER + PAID + "T1,GW2,450,1\n")
        assert current.id != 1 and results == {"T1": "conflicting_rows"}
        assert session.get(ReconciliationRun, 1).matched_rows == 1
        assert session.get(ReconciliationItem, 1).result.value == "matched"
        assert session.get(ReconciliationAudit, 1) is None
        assert session.get(ReconciliationAudit, current.id).raw_rows == 2


def test_import_result_remains_readable_after_closing_session(app):
    with Session(app.state.engine) as session:
        run = reconcile_csv(
            session, csv_text=HEADER, period_start=DAY, period_end=DAY, source_name="empty.csv"
        )
    assert run.status.value == "completed" and run.gateway_rows == 0


@pytest.mark.parametrize("header", [
    "廠商訂單編號,綠界訂單編號,交易金額,付款狀態",
    "特店訂單編號,綠界交易序號,交易金額,付款結果",
])
def test_chinese_trade_number_cannot_be_silently_skipped(db, header):
    add_order(db)
    for trade, expected in [("GW1", "matched"), ("GW2", "trade_no_mismatch")]:
        _, results = report(db, f"{header}\nT1,{trade},450,已付款\n")
        assert results == {"T1": expected}


def test_conflicting_chinese_trade_column_does_not_override_other_alias(db):
    add_order(db)
    header = "廠商訂單編號,綠界訂單編號,交易金額,付款狀態,TradeNo"
    run, results = report(db, header + "\nT1,GW2,450,已付款,GW1\n")
    assert run.status.value == "failed"
    assert not results


@pytest.mark.parametrize("other,expected", [
    ("900.00", "conflicting_rows"),
    ("450.00", "invalid_amount"),
])
def test_invalid_trade_amounts_remain_distinguishable(db, other, expected):
    add_order(db)
    text = f"T1,GW1,450.00,1\nT1,GW1,{other},1\n"
    run, results = report(db, HEADER + text)
    assert results == {"T1": expected}
    audit = db.get(ReconciliationAudit, run.id)
    assert audit.invalid_rows == 2 and run.matched_rows == 0
    assert "450.00" in audit.notes and other in audit.notes


def test_cross_order_trade_reuse_is_not_resolved_by_file_order(db):
    add_order(db)
    add_order(db, "T2", trade="GW1")
    add_order(db, "T3", trade="GW3")
    for lines in [(PAID, "T2,GW1,450,1\n"), ("T2,GW1,450,1\n", PAID)]:
        run, results = report(db, HEADER + "".join(lines) + "T3,GW3,450,1\n")
        assert results == {"T1": "shared_trade", "T2": "shared_trade", "T3": "matched"}
        assert (run.matched_rows, run.difference_rows) == (1, 2)
        audit = db.get(ReconciliationAudit, run.id)
        assert "第 2 行" in audit.notes and "第 3 行" in audit.notes
        assert "GW1" in audit.notes and "GW3" not in audit.notes


def test_trade_reuse_by_external_order_blocks_otherwise_matching_order(db):
    add_order(db)
    _, results = report(db, HEADER + PAID + "EXT,GW1,450,1\n")
    assert results == {"T1": "shared_trade", "EXT": "missing_local"}


@pytest.mark.parametrize("local,external", [(None, "X"), ("X", ""), (None, "")])
def test_missing_trade_is_not_evidence_of_payment(db, local, external):
    add_order(db, trade=local)
    add_order(db, "T2", trade="001")
    _, results = report(db, HEADER + f"T1,{external},450,1\nT2,001,450,1\n")
    assert results == {"T1": "unverified_trade", "T2": "matched"}


@pytest.mark.parametrize("status", [OrderStatus.EXPIRED, OrderStatus.FAILED])
def test_closed_orders_are_not_pending(db, status):
    add_order(db, status=status, paid=None)
    _, results = report(db, HEADER + "T1,GW1,450,pending\n", date_basis="created")
    assert results == {"T1": "status_mismatch"}


def test_paid_report_excludes_normal_unpaid_but_preserves_history_on_correction(db):
    add_order(db, "T2", status=OrderStatus.PENDING, paid=None, trade=None)
    empty, rows = report(db, HEADER)
    assert not rows and empty.local_rows == empty.difference_rows == 0
    assert "未付款排除 1" in db.get(ReconciliationAudit, empty.id).notes
    add_order(db, created=7)
    first, rows = report(db, HEADER)
    assert rows == {"T1": "missing_gateway"}
    for _ in range(2):
        current, rows = report(db, HEADER + PAID)
        assert rows == {"T1": "matched"} and current.local_rows == 1
    db.refresh(first)
    assert first.difference_rows == 1 and first.matched_rows == 0


@pytest.mark.parametrize("basis,column,stamp,expected", [
    ("paid", "付款日期", "2030/01/08 23:59:59", "matched"),
    ("paid", "PaymentDate", "2030-01-07T16:00:00Z", "matched"),
    ("paid", "PaymentDate", "2030-01-08T16:00:00Z", "date_mismatch"),
    ("paid", "付款日期", "2030/02/30", "date_mismatch"),
    ("paid", "付款日期", "", "date_mismatch"),
    ("created", "訂單日期", "2030-01-07", "date_mismatch"),
    ("created", "交易日期", "2030-01-08", "matched"),
])
def test_supplied_report_date_must_match_selected_local_day(db, basis, column, stamp, expected):
    add_order(db)
    text = HEADER.rstrip() + f",{column}\n" + PAID.rstrip() + f",{stamp}\n"
    run, rows = report(db, text, date_basis=basis)
    assert rows == {"T1": expected}
    if expected != "matched":
        assert "第 2 行" in db.get(ReconciliationAudit, run.id).notes


def test_dates_and_refunds_are_not_dropped_when_grouping(db):
    add_order(db)
    header = HEADER.rstrip() + ",付款日期,退款金額\n"
    line = PAID.rstrip() + ",2030-01-08,"
    _, rows = report(db, header + line + "20\n")
    assert rows == {"T1": "refund_review"}
    _, rows = report(db, header + line + "0\n" + line.replace("01-08", "01-09") + "0\n")
    assert rows == {"T1": "conflicting_rows"}


def test_empty_report_is_distinct_from_missing_orders_in_dashboard(client, db):
    def upload():
        return client.post(
            "/admin/reconciliation",
            data={"period_start": str(DAY), "period_end": str(DAY)},
            files={"report": ("empty.csv", HEADER.encode(), "text/csv")},
        ).text

    assert "無比對資料" in upload()
    add_order(db, created=7)
    page = upload()
    assert "待查" in page and "missing_gateway" in page


def test_one_trade_reused_in_local_orders_is_not_matched(db):
    add_order(db)
    add_order(db, "T2", trade="GW1")
    _, results = report(db, HEADER + PAID)
    assert results == {"T1": "shared_trade", "T2": "missing_gateway"}


def test_order_date_never_substitutes_for_payment_date(db):
    add_order(db, created=7)
    header = "訂單日期,廠商訂單編號,綠界訂單編號,交易金額,付款狀態\n"
    row = "2030-01-07 12:00:00,T1,GW1,450,已付款\n"
    _, results = report(db, header + row)
    assert results == {"T1": "matched"}
    _, results = report(db, header.rstrip() + ",退款日期\n" + row.rstrip() + ",2030-01-08\n")
    assert results == {"T1": "refund_review"}


def test_mixed_file_fails_closed_then_keeps_every_result_after_correction(db):
    add_order(db, "A", trade="GA")
    add_order(db, "B", trade="GB")
    add_order(db, "C", trade="GC")
    add_order(db, "D", paid=None, status=OrderStatus.PENDING, trade=None)
    add_order(db, "E", paid=None, trade=None)
    lines = "A,GA,450,1\nA,GA2,450,1\nB,GB,450,X9\nC,GC,450,1\nD,GD,450,1\n"
    failed, items = report(db, HEADER + lines + ",GZ,450,1\n")
    assert failed.status.value == "failed" and not items and "第 7 行" in failed.error_message
    run, items = report(db, HEADER + lines)
    assert items == {
        "A": "conflicting_rows", "B": "status_mismatch", "C": "matched",
        "D": "status_mismatch", "E": "unknown_payment_date",
    }
    audit = db.get(ReconciliationAudit, run.id)
    assert (audit.invalid_rows, audit.duplicate_rows, run.matched_rows, run.difference_rows) == (1, 1, 1, 4)
    assert all(f"第 {i} 行" in audit.notes for i in (2, 3, 4, 6))
