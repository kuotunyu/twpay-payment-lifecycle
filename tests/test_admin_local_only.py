"""營運頁沒有登入機制：經公開通道進來的請求一律拒絕。"""
import pytest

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
