"""FastAPI dependencies bound to the app instance (overridable in tests)."""
import re
from collections.abc import Iterator
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlmodel import Session

from .config import Settings

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


_LOCAL_HOST = re.compile(r"(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?", re.IGNORECASE)
_FORWARDED_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "cf-connecting-ip")


def require_local_request(request: Request) -> None:
    """營運頁沒有登入機制，只允許在本機直接開啟。

    公開通道（cloudflared、ngrok）會把外部請求轉到 localhost，來源 IP 因此都是
    127.0.0.1，不能用來判斷；改看 Host，以及通道轉送時加上的標頭。
    """
    local = _LOCAL_HOST.fullmatch(request.headers.get("host", ""))
    if not local or any(name in request.headers for name in _FORWARDED_HEADERS):
        raise HTTPException(
            status_code=403,
            detail="營運頁只能在本機開啟，請改用 http://localhost:8000/admin/operations",
        )


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.engine) as session:
        yield session
