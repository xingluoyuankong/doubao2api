"""Pure-HTTP QR login via ByteDance passport (no browser needed).

Flow (verified live 2026-12-16 from Huawei SG):
  GET /passport/web/get_qrcode/?aid=497858&next=https://www.doubao.com/chat
      -> data.qrcode (base64 PNG), data.token, data.expire_time
  GET /passport/web/check_qrconnect/?aid=497858&token=...&next=...
      -> data.status: new | scanned | confirmed | expired ...
  On confirmed, the response sets sessionid cookies; caller stores them.

Credential values are never logged or returned to the client.
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

import httpx

AID = "497858"
BASE = "https://www.doubao.com"
NEXT = "https://www.doubao.com/chat"
_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Referer": "https://www.doubao.com/",
    "Accept": "application/json, text/plain, */*",
}


class QrLoginError(Exception):
    pass


async def fetch_qrcode() -> Dict[str, Any]:
    async with httpx.AsyncClient(headers=_HEADERS, timeout=15) as c:
        r = await c.get(f"{BASE}/passport/web/get_qrcode/",
                        params={"aid": AID, "next": NEXT})
    data = (r.json() or {}).get("data") or {}
    if data.get("error_code") not in (0, None) or not data.get("token"):
        raise QrLoginError(f"get_qrcode failed: {data.get('description') or r.status_code}")
    # Upstream qrcode is already a full data URI ("data:image/png;base64,...").
    # Strip any prefix so callers get pure base64; also return a ready data URI.
    raw = str(data.get("qrcode") or "")
    b64 = raw.split(",", 1)[1] if raw.startswith("data:") and "," in raw else raw
    if not b64:
        raise QrLoginError("get_qrcode returned empty qrcode image")
    return {"token": data["token"], "qrcode_png_base64": b64,
            "qrcode_data_uri": "data:image/png;base64," + b64,
            "expire_time": data.get("expire_time"),
            "note": "用豆包/抖音 App 扫码并确认，扫码后前端轮询 /v1/session/qr-status。"}


async def check_qr_status(token: str) -> Tuple[str, Dict[str, str]]:
    """Return (status, cookies). Cookies only non-empty on confirmed."""
    async with httpx.AsyncClient(headers=_HEADERS, timeout=15) as c:
        r = await c.get(f"{BASE}/passport/web/check_qrconnect/",
                        params={"aid": AID, "token": token, "next": NEXT})
    data = (r.json() or {}).get("data") or {}
    status = str(data.get("status") or "unknown")
    cookies: Dict[str, str] = {}
    if status == "confirmed":
        for name in ("sessionid", "sessionid_ss", "ttwid", "passport_csrf_token"):
            v = r.cookies.get(name)
            if v:
                cookies[name] = v
    return status, cookies
