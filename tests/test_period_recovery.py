"""Replay synthetic recurring events without calling a payment provider."""

import pytest
from sqlmodel import Session, select

from test_notifications import ecpay_payment_payload
from test_operations import (
    ecpay_period_payload,
    period_action_response,
    period_query_response,
    place_subscription,
)
from twpay_checkout.models import (
    Subscription,
    SubscriptionCharge,
    SubscriptionQueryLog,
    SubscriptionQueryOutcome,
    SubscriptionStatus,
)


def notify(client, order_no: str) -> None:
    response = client.post(
        "/callbacks/ecpay/notify", data=ecpay_payment_payload(order_no)
    )
    assert response.text == "1|OK"


def test_cancel_during_period_query_cannot_reactivate(client, app):
    order_no = place_subscription(client)
    notify(client, order_no)
    with Session(app.state.engine) as session:
        sid = session.exec(select(Subscription)).one().id

    def query(_url, _fields):
        app.state.ecpay_form_transport = lambda *_: period_action_response(order_no)
        response = client.post(
            f"/admin/subscriptions/{sid}/cancel", follow_redirects=False
        )
        assert "subscription=applied" in response.headers["location"]
        return period_query_response(order_no)

    app.state.ecpay_form_transport = query
    client.post(f"/admin/subscriptions/{sid}/query", follow_redirects=False)
    with Session(app.state.engine) as session:
        sub = session.get(Subscription, sid)
        assert sub.status == SubscriptionStatus.CANCELED
        assert sub.success_times == 1
        assert (
            session.exec(select(SubscriptionQueryLog)).one().outcome
            == SubscriptionQueryOutcome.REJECTED
        )
        assert not session.exec(select(SubscriptionCharge)).all()


@pytest.mark.parametrize("remote_status", ["0", "2"])
def test_late_first_payment_leaves_terminal_plan_alone(client, app, remote_status):
    order_no = place_subscription(client)
    app.state.ecpay_form_transport = lambda *_: period_query_response(
        order_no, ExecStatus=remote_status, TotalSuccessTimes=3, TotalSuccessAmount=1350
    )
    with Session(app.state.engine) as session:
        sid = session.exec(select(Subscription)).one().id
    client.post(f"/admin/subscriptions/{sid}/query", follow_redirects=False)
    expected = (
        SubscriptionStatus.CANCELED
        if remote_status == "0"
        else SubscriptionStatus.COMPLETED
    )
    with Session(app.state.engine) as session:
        assert session.get(Subscription, sid).status == expected
    notify(client, order_no)
    with Session(app.state.engine) as session:
        assert session.get(Subscription, sid).status == expected


def test_terminal_recovery_is_repeatable_but_reactivation_is_rejected(client, app):
    order_no = place_subscription(client)
    with Session(app.state.engine) as session:
        sid = session.exec(select(Subscription)).one().id
    for code in ("0", "0", "1", "unknown"):
        app.state.ecpay_form_transport = lambda *_, status=code: period_query_response(
            order_no, ExecStatus=status
        )
        client.post(f"/admin/subscriptions/{sid}/query", follow_redirects=False)
    with Session(app.state.engine) as session:
        assert session.get(Subscription, sid).status == SubscriptionStatus.CANCELED
        logs = session.exec(
            select(SubscriptionQueryLog).order_by(SubscriptionQueryLog.id)
        ).all()
        assert [log.outcome for log in logs] == [
            SubscriptionQueryOutcome.SYNCED
        ] * 2 + [SubscriptionQueryOutcome.REJECTED] * 2
        assert [log.recovered_charges for log in logs] == [2, 0, 0, 0]
        assert len(session.exec(select(SubscriptionCharge)).all()) == 2


def test_outdated_query_cannot_reduce_recurring_totals(client, app):
    order_no = place_subscription(client)
    notify(client, order_no)
    client.post("/callbacks/ecpay/period", data=ecpay_period_payload(order_no))
    with Session(app.state.engine) as session:
        sid = session.exec(select(Subscription)).one().id
    app.state.ecpay_form_transport = lambda *_: period_query_response(
        order_no, TotalSuccessTimes=1, TotalSuccessAmount=450, ExecLog=[]
    )
    client.post(f"/admin/subscriptions/{sid}/query", follow_redirects=False)
    with Session(app.state.engine) as session:
        sub = session.get(Subscription, sid)
        assert (sub.success_times, sub.success_amount) == (2, 900)
        assert (
            session.exec(select(SubscriptionQueryLog)).one().outcome
            == SubscriptionQueryOutcome.REJECTED
        )
