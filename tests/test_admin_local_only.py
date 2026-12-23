"""營運頁沒有登入機制：經公開通道進來的請求、其他網站代送的表單一律拒絕。"""
import pytest
from sqlmodel import Session, select

from twpay_checkout.models import RefundRequest

from conftest import place_order

PUBLIC = "demo.trycloudflare.com"


def _paths(app, prefix="/admin"):
    for path, methods in app.openapi()["paths"].items():
        if path.startswith(prefix):
            for method in methods:
                yield method, path.replace("{", "").replace("}", "")


def test_every_admin_route_rejects_public_host(client, app):
    routes = list(_paths(app))
    assert ("get", "/admin/operations") in routes
    assert ("get", "/admin/notifications") in routes
    for method, path in routes:
        response = client.request(method, path, headers={"host": PUBLIC})
        assert response.status_code == 403, (method, path)


@pytest.mark.parametrize(
    "headers",
    [
        {"x-forwarded-for": "203.0.113.9"},
        {"x-forwarded-host": PUBLIC},
        {"cf-connecting-ip": "203.0.113.9"},
        {"forwarded": "for=203.0.113.9"},
        {"host": "localhost.evil.test"},
        {"host": "evil.test@localhost"},
        {"host": "192.168.1.20:8000"},
    ],
)
def test_admin_rejects_tunnel_rewriting_host_and_lookalikes(client, headers):
    assert client.get("/admin/operations", headers=headers).status_code == 403


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000", "LOCALHOST"])
def test_admin_opens_locally(client, host):
    assert client.get("/admin/operations", headers={"host": host}).status_code == 200


def test_shop_and_callbacks_stay_reachable_through_tunnel(client):
    public = {"host": PUBLIC, "x-forwarded-for": "203.0.113.9"}
    assert client.get("/", headers=public).status_code == 200
    # 簽章錯誤的通知仍由回呼端點自己處理，不會被 403 擋下
    assert client.post("/callbacks/ecpay/return", headers=public, data={}).status_code != 403


CROSS_SITE = [
    {"sec-fetch-site": "cross-site", "origin": "https://evil.test"},
    {"sec-fetch-site": "same-site", "origin": "http://localhost:3000"},
    # 沒有 Sec-Fetch-Site 的舊瀏覽器：改比對 Origin
    {"origin": "https://evil.test"},
    {"origin": "http://localhost:3000"},
    {"origin": "null"},
]


@pytest.mark.parametrize("headers", CROSS_SITE)
def test_every_admin_post_rejects_other_sites(client, app, headers):
    posts = [path for method, path in _paths(app) if method == "post"]
    assert "/admin/orders/order_no/refund" in posts
    for path in posts:
        assert client.post(path, headers=headers).status_code == 403, path


@pytest.mark.parametrize(
    ("headers", "status", "rows"),
    [
        (CROSS_SITE[0], 403, 0),
        ({"sec-fetch-site": "same-origin", "origin": "http://localhost:8000"}, 303, 1),
        ({"origin": "http://localhost:8000"}, 303, 1),
        ({}, 303, 1),  # curl 等非瀏覽器工具不帶這兩個標頭
    ],
)
def test_refund_is_recorded_only_from_the_admin_page(client, app, headers, status, rows):
    order_no = place_order(client, "ecpay", "credit_card")
    response = client.post(
        f"/admin/orders/{order_no}/refund",
        data={"amount": "1", "action": "refund", "idempotency_key": "csrf-check-001"},
        headers=headers,
        follow_redirects=False,
    )
    assert response.status_code == status
    with Session(app.state.engine) as session:
        assert len(session.exec(select(RefundRequest)).all()) == rows


def test_link_from_other_site_still_opens_admin(client):
    headers = {"sec-fetch-site": "cross-site"}
    assert client.get("/admin/operations", headers=headers).status_code == 200


def test_gateway_browser_return_is_not_blocked(client):
    # 金流頁面付款後由瀏覽器跨站 POST 導回，不能套用營運頁的同源檢查
    headers = {"sec-fetch-site": "cross-site", "origin": "https://payment-stage.ecpay.com.tw"}
    for path in ("/callbacks/ecpay/return", "/callbacks/newebpay/return"):
        assert client.post(path, headers=headers, data={}).status_code != 403
