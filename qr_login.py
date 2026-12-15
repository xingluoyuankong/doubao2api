"""Pure-HTTP QR login via ByteDance passport (wang/LiveSub flow).

Full flow (all steps share one cookie jar + CSRF token; skipping any of
them makes check_qrconnect never confirm -- that was the 2026-12-16 bug):
  1. GET doubao.com/            -> ttwid + base cookies
  2. GET /passport/safe/csrf_token/?aid=497858 -> passport_csrf_token
  3. GET /passport/web/get_qrcode/ (x-tt-passport-csrf-token header)
       -> data.qrcode (data URI PNG), data.token, data.expire_time
  4. Poll /passport/web/check_qrconnect/ with same cookies + CSRF header
       -> data.status: new | scanned | confirmed | expired
  5. On confirmed, follow data.redirect_url collecting Set-Cookie on
     every hop -> sessionid + full cookies.

Pending QR sessions (cookies + csrf) are kept server-side keyed by token
until expiry; the client only ever sees the token and the QR image.
Credential values are never logged or returned to the client.
"""
from __future__ import annotations

import time
from typing import Any, Dict, Tuple
from urllib.parse import quote

import httpx

AID = "497858"
BASE = "https://www.doubao.com"
NEXT = "https://www.doubao.com"
_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Referer": "https://www.doubao.com/chat/login",
    "Origin": "https://www.doubao.com",
    "Accept": "application/json, text/plain, */*",
}

# token -> {"cookies": {...}, "csrf": str, "expire": epoch}
_PENDING: Dict[str, Dict[str, Any]] = {}


class QrLoginError(Exception):
    pass


def _prune() -> None:
    now = time.time()
    for tok in [t for t, v in _PENDING.items() if v["expire"] < now]:
        _PENDING.pop(tok, None)


def _jar_cookies(client: httpx.AsyncClient) -> Dict[str, str]:
    return {c.name: c.value for c in client.cookies.jar}


async def fetch_qrcode() -> Dict[str, Any]:
    _prune()
    async with httpx.AsyncClient(headers=_HEADERS, timeout=15,
                                 follow_redirects=True) as c:
        await c.get(BASE + "/")
        csrf = c.cookies.get("passport_csrf_token") or ""
        if not csrf:
            r = await c.get(f"{BASE}/passport/safe/csrf_token/",
                            params={"aid": AID})
            try:
                csrf = ((r.json() or {}).get("data") or {}).get(
                    "passport_csrf_token", "") or ""
            except Exception:
                csrf = ""
            csrf = csrf or c.cookies.get("passport_csrf_token") or ""
        headers = dict(_HEADERS)
        if csrf:
            headers["x-tt-passport-csrf-token"] = csrf
        r = await c.get(f"{BASE}/passport/web/get_qrcode/",
                        params={"aid": AID, "next": NEXT}, headers=headers)
        cookies = _jar_cookies(c)
    try:
        payload = r.json() or {}
    except Exception:
        raise QrLoginError(f"获取二维码失败：上游返回非 JSON（HTTP {r.status_code}）")
    data = payload.get("data") or {}
    if data.get("error_code") not in (0, None) or not data.get("token"):
        raise QrLoginError(
            f"获取二维码失败：{data.get('description') or payload.get('message') or r.status_code}")
    raw = str(data.get("qrcode") or "")
    b64 = raw.split(",", 1)[1] if raw.startswith("data:") and "," in raw else raw
    if not b64:
        raise QrLoginError("获取二维码失败：上游返回空图片")
    expire = data.get("expire_time")
    _PENDING[data["token"]] = {
        "cookies": cookies, "csrf": csrf,
        "expire": time.time() + 300,
    }
    return {"token": data["token"], "qrcode_png_base64": b64,
            "qrcode_data_uri": "data:image/png;base64," + b64,
            "expire_time": expire,
            "note": "用豆包/抖音 App 扫码并确认，扫码后前端轮询 /v1/session/qr-status。"}


async def check_qr_status(token: str) -> Tuple[str, Dict[str, str]]:
    """Return (status, cookies). Cookies only non-empty on confirmed."""
    _prune()
    pend = _PENDING.get(token)
    if pend is None:
        return "expired", {}
    headers = dict(_HEADERS)
    if pend["csrf"]:
        headers["x-tt-passport-csrf-token"] = pend["csrf"]
    async with httpx.AsyncClient(headers=headers, timeout=15,
                                 cookies=pend["cookies"],
                                 follow_redirects=False) as c:
        r = await c.get(f"{BASE}/passport/web/check_qrconnect/",
                        params={"aid": AID, "token": token, "next": NEXT})
        pend["cookies"].update(_jar_cookies(c))
        try:
            payload = r.json() or {}
        except Exception:
            return "unknown", {}
        data = payload.get("data") or {}
        if data.get("error_code") not in (0, None):
            desc = str(data.get("description") or "").lower()
            if "expired" in desc or "过期" in desc:
                _PENDING.pop(token, None)
                return "expired", {}
            return "unknown", {}
        status = str(data.get("status") or "unknown")
        if status == "expired":
            _PENDING.pop(token, None)
            return status, {}
        if status != "confirmed":
            return status, {}
        # Confirmed: follow redirect_url hop by hop, collecting cookies.
        cookies = dict(pend["cookies"])
        redirect = str(data.get("redirect_url") or "")
        if redirect:
            async with httpx.AsyncClient(headers=_HEADERS, timeout=15,
                                         cookies=cookies,
                                         follow_redirects=True) as c2:
                await c2.get(redirect)
                cookies.update(_jar_cookies(c2))
        _PENDING.pop(token, None)
        keep = {k: v for k, v in cookies.items() if v}
        return status, keep
