"""doubao2api-unified — FastAPI gateway.

Upstream: Hu410-protocol client (doubao_client.py, POST /chat/completion).
Chat requests are built from the model's routing profile (models.py):
model_item_key is written in three places in the request body
(conversation_init_ext / model_config / aggregate_params) plus
agent_mode / conversation_mode / reasoning_effort.

Without a Doubao account every upstream call still fails loudly (401 when
there is no session, 503 when the session is unverified), never with a
fabricated success. A session becomes verified only after
POST /v1/session/verify gets a real upstream 200. See DESIGN.md.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from admin_auth import (COOKIE_NAME, SESSION_TTL_S, attempt_login,
                        check_admin_cookie, invalidate_session)
from auth import (is_verified, load_cookies, load_session_params,
                  mark_verified, session_status, store_session)
from doubao_client import DoubaoClient, UpstreamError, extract_text_from_event
from models import WEB_MODELS, find_model, list_models_payload
from signing_fallback import SigningUnavailable, is_signature_error  # noqa: F401  (fallback contract)
from tool_calling import (build_continuation_prompt, coerce_tool_arguments,
                          convert_messages_with_tools,
                          deduplicate_continuation,
                          detect_truncated_tool_call, filter_tool_calls,
                          has_complete_tool_calls, is_tool_call_start,
                          parse_tool_calls_xml, strip_tool_call_blocks,
                          tool_choice_instruction)

# Tool-call rounds are logged (model, tools, parsed calls, finish reason,
# dropped rounds, continuation) so a multi-round agent session is
# auditable per request. Nothing credential-bearing is logged.
_tool_log = logging.getLogger("doubao2api.tools")


def _tool_env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default

app = FastAPI(title="doubao2api-unified", version="0.4.0-panel")
_STARTED_AT = time.time()
from collections import deque
_REQ_LOG = deque(maxlen=300)
_STATS = {"requests": 0, "errors": 0, "chat_ok": 0, "chat_err": 0}


@app.middleware("http")
async def _request_log(request: Request, call_next):
    t0 = time.time()
    resp = await call_next(request)
    ms = int((time.time() - t0) * 1000)
    _STATS["requests"] += 1
    if resp.status_code >= 400:
        _STATS["errors"] += 1
    if request.url.path == "/v1/chat/completions":
        _STATS["chat_ok" if resp.status_code < 400 else "chat_err"] += 1
    _REQ_LOG.append({"ts": time.strftime("%H:%M:%S"), "method": request.method,
                     "path": request.url.path, "status": resp.status_code, "ms": ms})
    return resp

# In-memory expert-degradation flag (wang ExpertQuotaTracker, skeleton form).
_EXPERT_DEGRADED = False

_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _admin_error(request: Request):
    """401 unless the request carries a live admin session cookie."""
    if check_admin_cookie(request) is None:
        return JSONResponse({"error": {"code": "admin_unauthorized",
                                       "message": "未登录管理员：请先在控制台登录页登录（账号 admin）。"}},
                            status_code=401)
    return None


@app.get("/", include_in_schema=False)
async def console_index(request: Request):
    """Root: console for a logged-in admin, login page otherwise.

    The console used to be open to anyone who opened the domain; it now
    requires the admin login (see admin_auth.py). /health and /v1/models
    stay public: newapi reads the model catalog and health from them.
    """
    if check_admin_cookie(request) is None:
        login = _STATIC_DIR / "login.html"
        if not login.is_file():
            return JSONResponse({"detail": "登录页缺失：static/login.html 不存在"}, status_code=500)
        return FileResponse(str(login), media_type="text/html; charset=utf-8")
    index = _STATIC_DIR / "index.html"
    if not index.is_file():
        return JSONResponse({"detail": "控制台页面缺失：static/index.html 不存在"}, status_code=500)
    return FileResponse(str(index), media_type="text/html; charset=utf-8")


@app.get("/static/login.html", include_in_schema=False)
async def login_page():
    """The login page itself must stay public, or nobody could log in."""
    login = _STATIC_DIR / "login.html"
    if not login.is_file():
        return JSONResponse({"detail": "登录页缺失：static/login.html 不存在"}, status_code=500)
    return FileResponse(str(login), media_type="text/html; charset=utf-8")


@app.get("/static/index.html", include_in_schema=False)
async def console_page(request: Request):
    """The console body is admin-only; unauthenticated requests get 401."""
    err = _admin_error(request)
    if err is not None:
        return err
    index = _STATIC_DIR / "index.html"
    if not index.is_file():
        return JSONResponse({"detail": "控制台页面缺失：static/index.html 不存在"}, status_code=500)
    return FileResponse(str(index), media_type="text/html; charset=utf-8")


@app.get("/auth/status")
async def auth_status(request: Request):
    user = check_admin_cookie(request)
    return {"logged_in": user is not None, "username": user}


@app.post("/auth/login")
async def auth_login(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    status, message, token = attempt_login(
        request, str(body.get("username", "")), str(body.get("password", "")))
    if token is None:
        return JSONResponse({"error": {"code": "login_failed", "message": message}},
                            status_code=status)
    resp = JSONResponse({"logged_in": True, "username": "admin", "message": message})
    resp.set_cookie(COOKIE_NAME, token, max_age=SESSION_TTL_S, httponly=True,
                    samesite="lax", path="/",
                    secure=request.headers.get("x-forwarded-proto") == "https")
    return resp


@app.post("/auth/logout")
async def auth_logout(request: Request):
    invalidate_session(request)
    resp = JSONResponse({"logged_in": False, "message": "已登出"})
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


def _require_api_key(request: Request) -> bool:
    expected = os.environ.get("DOUBAO_API_KEY", "")
    if not expected:
        return True  # wang behaviour: empty key means no auth (deployment MUST set one)
    auth = request.headers.get("Authorization", "")
    return auth == f"Bearer {expected}"


def _auth_error(request: Request):
    if not _require_api_key(request):
        return JSONResponse({"error": {"code": "unauthorized",
                                       "message": "Authorization Bearer 与 DOUBAO_API_KEY 不一致"}},
                            status_code=401)
    return None


def _upstream_error():
    cookies = load_cookies()
    if not cookies.get("sessionid"):
        return JSONResponse(
            {"error": {"code": "not_logged_in",
                       "message": "未登录：没有 sessionid。请用 /v1/session/qr-login 扫码、/v1/session/cookie 导入 Cookie、或 /v1/session/import 导入已登录会话。"}},
            status_code=401)
    return JSONResponse(
        {"error": {"code": "upstream_not_verified",
                   "message": "会话已保存但未验证：上游未返回过 200。等主人提供账号并完成一次真实上游调用后才可聊天/生图。"}},
        status_code=503)


@app.get("/health")
async def health() -> Dict[str, Any]:
    st = session_status()
    return {"status": "ok" if st["verified"] else "not_ready",
            "logged_in": st["logged_in"], "verified": st["verified"],
            "expert_degraded": _EXPERT_DEGRADED,
            "qianwen_ready": False,
            "models_routable": len(WEB_MODELS),
            "routing_verified_count": sum(1 for m in WEB_MODELS if m.get("verified_routing")),
            "upstream_client": "hu410-chat-completion",
            "skeleton": False,
            "note": "已接 Hu410 协议上游客户端（POST /chat/completion）。verified 仍 false：需账号登录并经 /v1/session/verify 拿到一次真实上游 200；logged_in 只表示本地有 sessionid，不代表上游可用。"}


@app.get("/v1/models")
async def list_models(request: Request):
    err = _auth_error(request)
    if err is not None:
        return err
    return list_models_payload()


@app.get("/admin")
async def admin(request: Request):
    err = _admin_error(request)
    if err is not None:
        return err
    st = session_status()
    return {"service": "doubao2api-unified", "version": "0.2.2-admin-auth",
            "logged_in": st["logged_in"], "verified": st["verified"],
            "models_routable": len(WEB_MODELS),
            "routing_verified_count": sum(1 for m in WEB_MODELS if m.get("verified_routing")),
            "note": "管理页：只返状态，不暴露凭证。verified_routing 全为 false，直到账号实测放行。"}


@app.get("/api/panel/state")
async def panel_state(request: Request):
    err = _admin_error(request)
    if err is not None:
        return err
    st = session_status()
    return {"version": "0.4.0-panel", "uptime_s": int(time.time() - _STARTED_AT),
            "logged_in": st["logged_in"], "verified": st["verified"],
            "models_routable": len(WEB_MODELS),
            "routing_verified_count": sum(1 for m in WEB_MODELS if m.get("verified_routing")),
            "stats": dict(_STATS)}


@app.get("/api/panel/logs")
async def panel_logs(request: Request):
    err = _admin_error(request)
    if err is not None:
        return err
    return {"logs": list(reversed(_REQ_LOG))[:200]}


@app.get("/v1/session/status")
async def session_status_ep(request: Request):
    err = _admin_error(request)
    if err is not None:
        return err
    return session_status()


@app.post("/v1/session/qr-login")
async def qr_login(request: Request):
    err = _admin_error(request)
    if err is not None:
        return err
    from qr_login import QrLoginError, fetch_qrcode
    try:
        return await fetch_qrcode()
    except QrLoginError as exc:
        return JSONResponse({"error": {"code": "qr_login_failed", "message": str(exc)}},
                            status_code=502)


@app.post("/v1/session/qr-status")
async def qr_status(request: Request, body: Dict[str, Any]):
    err = _admin_error(request)
    if err is not None:
        return err
    token = (body or {}).get("token", "")
    if not isinstance(token, str) or not token.strip():
        return JSONResponse({"error": {"code": "bad_request",
                                       "message": "需要 token 字段"}}, status_code=400)
    from qr_login import check_qr_status
    status, cookies = await check_qr_status(token.strip())
    if status == "confirmed" and cookies.get("sessionid"):
        stored = store_session(cookies)
        return {"status": status, "stored": True, "logged_in": True,
                "verified": stored["verified"],
                "note": "扫码登录成功，会话已保存。点「验证会话」实测上游。"}
    if status == "confirmed":
        return {"status": status, "stored": False, "logged_in": False,
                "error": {"code": "confirmed_no_session",
                          "message": "手机已确认，但上游没返回 sessionid。请重新发起扫码再扫一次；仍失败请用 Cookie 导入。"}}
    return {"status": status, "stored": False, "logged_in": False}


@app.post("/v1/session/cookie")
async def cookie_login(request: Request, body: Dict[str, Any]):
    err = _admin_error(request)
    if err is not None:
        return err
    sessionid = (body or {}).get("sessionid", "")
    if not isinstance(sessionid, str) or not sessionid.strip():
        return JSONResponse({"error": {"code": "bad_request",
                                       "message": "需要 sessionid 字段"}}, status_code=400)
    try:
        return store_session({"sessionid": sessionid.strip()})
    except ValueError as exc:
        return JSONResponse({"error": {"code": "bad_request", "message": str(exc)}}, status_code=400)


@app.post("/v1/session/import")
async def session_import(request: Request, body: Dict[str, Any]):
    """Import an already-logged-in browser session (cookies + device params).

    This is the feasible 'OAuth / session import' path: Doubao has no public
    OAuth client flow for a 2api gateway, so the import is a session file.
    """
    err = _admin_error(request)
    if err is not None:
        return err
    cookies = (body or {}).get("cookies", {})
    params = (body or {}).get("params", {})
    if not isinstance(cookies, dict) or not cookies.get("sessionid"):
        return JSONResponse({"error": {"code": "bad_request",
                                       "message": "需要 cookies.sessionid"}}, status_code=400)
    try:
        return store_session({str(k): str(v) for k, v in cookies.items()},
                             {str(k): str(v) for k, v in params.items()} if isinstance(params, dict) else {})
    except ValueError as exc:
        return JSONResponse({"error": {"code": "bad_request", "message": str(exc)}}, status_code=400)


def _upstream_stub(request: Request):
    err = _admin_error(request)
    if err is not None:
        return err
    err = _auth_error(request)
    if err is not None:
        return err
    return _upstream_error()


def _resolve_chat_model(body: Dict[str, Any]):
    """Resolve the requested model id to a WEB_MODELS chat entry.

    Returns (entry, None) on success, (None, error_response) on failure.
    Unknown ids and non-chat models (image/music/video/qianwen via this
    endpoint) are rejected with 400 -- before any session check, so the
    caller learns the model is wrong instead of getting a misleading 401.
    """
    model_id = (body or {}).get("model") or "doubao"
    entry = find_model(model_id)
    if entry is None:
        return None, JSONResponse(
            {"error": {"code": "model_not_found",
                       "message": f"未知模型 {model_id}：见 GET /v1/models（共 {len(WEB_MODELS)} 个可路由模型）"}},
            status_code=400)
    if entry.get("kind") != "chat":
        return None, JSONResponse(
            {"error": {"code": "model_not_chat",
                       "message": f"模型 {model_id} 不是聊天模型（kind={entry.get('kind')}），请用对应的生成端点"}},
            status_code=400)
    return entry, None


def _openai_error(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}},
                        status_code=status)


def _openai_response(model_id: str, text: str) -> Dict[str, Any]:
    now = int(time.time())
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": now,
        "model": model_id,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "note": "usage 为 0：上游 SSE 不返回 token 数，不编造。",
    }


def _openai_tool_response(model_id: str, text: str,
                          tool_calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """OpenAI-format response for a turn that ends in tool calls.

    ``text`` is the model's reply with the <tool_call> blocks stripped
    (may be "" -> None, per OpenAI convention when only calls remain).
    The calls themselves were parsed from the model's text output --
    the Doubao web chat API has no native tool_calls channel, so this is
    text simulation (wang's tool_calling.py), not a protocol feature.
    """
    now = int(time.time())
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": now,
        "model": model_id,
        "choices": [{"index": 0,
                     "message": {"role": "assistant",
                                 "content": text or None,
                                 "tool_calls": tool_calls},
                     "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "note": "usage 为 0：上游 SSE 不返回 token 数，不编造。tool_calls 系文本仿真解析，非上游原生通道。",
    }


def _tool_names(tools: List[Dict[str, Any]]) -> List[str]:
    return [((t.get("function") or {}).get("name") or "")
            for t in (tools or []) if isinstance(t, dict)]


def _build_tool_prompt(messages: List[Dict[str, Any]], tools: List[Dict[str, Any]],
                       tool_choice: Any) -> str:
    """Flatten one OpenAI tool turn into the single text prompt Doubao gets.

    The client drives the loop: it executes the tools and sends role:tool
    results back, and this prompt carries the tool definitions, the whole
    history (assistant tool_calls reconstructed as <tool_call> blocks,
    tool results as [工具调用结果] text) and the current task, back to
    the model on every round. Old rounds past DOUBAO_TOOL_MAX_ROUNDS
    (default 5) are dropped inside convert_messages_with_tools.
    """
    prompt = convert_messages_with_tools(
        messages, tools,
        max_chars=_tool_env_int("DOUBAO_TOOL_MAX_PROMPT_CHARS", 70000),
        max_tool_rounds=_tool_env_int("DOUBAO_TOOL_MAX_ROUNDS", 5))
    instruction = tool_choice_instruction(tool_choice, tools)
    if instruction:
        prompt += f"\n\n[工具选择要求]\n{instruction}"
    return prompt


def _parse_tool_turn(text: str, tools: List[Dict[str, Any]],
                     parallel: Optional[bool]) -> Optional[List[Dict[str, Any]]]:
    """Parse + whitelist + coerce one model reply into OpenAI tool_calls."""
    parsed = parse_tool_calls_xml(text) if text else None
    parsed = filter_tool_calls(parsed, tools)
    if not parsed:
        return None
    parsed = coerce_tool_arguments(parsed)
    if parallel is False and len(parsed) > 1:
        _tool_log.info("parallel_tool_calls=false: keeping first of %d calls",
                       len(parsed))
        parsed = parsed[:1]
    return parsed


async def _tool_turn_text(client: DoubaoClient, tool_messages: List[Dict[str, Any]],
                          profile: Dict[str, Any], model_id: str,
                          tools: List[Dict[str, Any]]) -> str:
    """One upstream text call for a tool turn, with a single auto-continue.

    If the model was cut off mid-<tool_call> (truncated output), ask once
    for a continuation and deduplicate the join, exactly as wang does for
    qianwen. One attempt only, then whatever we have is what we parse.
    """
    text = await client.chat_completion(tool_messages, profile)
    if text and detect_truncated_tool_call(text):
        _tool_log.info("model=%s truncated tool_call, auto-continuing once",
                       model_id)
        cont = await client.chat_completion(
            [{"role": "user", "content": build_continuation_prompt(text)}],
            profile)
        text = deduplicate_continuation(text, cont or "")
    return text


async def _chat_stream_sse(model_id: str, messages: list, profile: Dict[str, Any]):
    """Yield OpenAI-format SSE chunks from the upstream text stream."""
    client = DoubaoClient(load_cookies(), load_session_params())
    chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    def chunk(content: str, finish: str | None = None) -> str:
        payload = {"id": chunk_id, "object": "chat.completion.chunk", "created": created,
                   "model": model_id,
                   "choices": [{"index": 0,
                                "delta": {"content": content} if content else {},
                                "finish_reason": finish}]}
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    try:
        async for event in client.chat_completion_stream(messages, profile):
            text = extract_text_from_event(event)
            if text and not text.startswith("[错误]"):
                yield chunk(text)
            elif event.get("event") in ("error", "STREAM_ERROR"):
                err = (event.get("data", {}) or {}).get("error_msg", "upstream error")
                yield f"data: {json.dumps({'error': {'code': 'upstream_error', 'message': str(err)}}, ensure_ascii=False)}\n\n"
                return
            if event.get("event") in ("SSE_REPLY_END", "STREAM_END"):
                break
    except UpstreamError as exc:
        yield f"data: {json.dumps({'error': {'code': 'upstream_error', 'message': str(exc)}}, ensure_ascii=False)}\n\n"
        return
    yield chunk("", finish="stop")
    yield "data: [DONE]\n\n"


async def _chat_stream_sse_tools(model_id: str, tool_messages: list,
                                 profile: Dict[str, Any],
                                 tools: List[Dict[str, Any]],
                                 parallel: Optional[bool]):
    """Stream one tool turn as OpenAI SSE chunks.

    Text before the first <tool_call> is emitted as content deltas as it
    arrives (held back only from the first "<tool_call" -- or a tail that
    could become one -- exactly like Magpie's Streamer/heldFrom); the
    tool calls themselves are emitted as tool_calls deltas at the end,
    with finish_reason "tool_calls". A reply that parses to no call is
    streamed as plain text with finish_reason "stop". A complete-looking
    block that fails to parse is flushed as content, never swallowed
    (wang's behaviour in _stream_chat).
    """
    client = DoubaoClient(load_cookies(), load_session_params())
    chunk_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    def chunk(delta: Dict[str, Any], finish: str | None = None) -> str:
        payload = {"id": chunk_id, "object": "chat.completion.chunk",
                   "created": created, "model": model_id,
                   "choices": [{"index": 0, "delta": delta,
                                "finish_reason": finish}]}
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def held_from(text: str) -> int:
        at = text.find("<tool_call>")
        if at >= 0:
            return at
        for n in range(min(len("<tool_call>") - 1, len(text)), 0, -1):
            if "<tool_call>".startswith(text[-n:]):
                return len(text) - n
        return len(text)

    full = ""
    emitted = ""
    shown = 0
    try:
        async for event in client.chat_completion_stream(tool_messages, profile):
            etype = event.get("event", "")
            if etype in ("error", "STREAM_ERROR"):
                err = (event.get("data", {}) or {}).get("error_msg", "upstream error")
                yield f"data: {json.dumps({'error': {'code': 'upstream_error', 'message': str(err)}}, ensure_ascii=False)}\n\n"
                return
            if etype in ("STREAM_MSG_NOTIFY", "STREAM_CHUNK", "CHUNK_DELTA"):
                text = extract_text_from_event(event)
                if not text or text.startswith("[错误]"):
                    continue
                # Same accumulation rule as DoubaoClient.chat_completion:
                # NOTIFY is a full snapshot, CHUNK/DELTA append.
                full = text if etype == "STREAM_MSG_NOTIFY" else emitted + text
                emitted = full
                upto = held_from(full)
                if upto > shown:
                    yield chunk({"content": full[shown:upto]})
                    shown = upto
            if etype in ("SSE_REPLY_END", "STREAM_END"):
                break
    except UpstreamError as exc:
        yield f"data: {json.dumps({'error': {'code': 'upstream_error', 'message': str(exc)}}, ensure_ascii=False)}\n\n"
        return
    if detect_truncated_tool_call(full):
        _tool_log.info("model=%s stream truncated tool_call, auto-continuing once",
                       model_id)
        try:
            cont = await client.chat_completion(
                [{"role": "user", "content": build_continuation_prompt(full)}],
                profile)
            full = deduplicate_continuation(full, cont or "")
            emitted = full
        except (UpstreamError, Exception) as exc:  # noqa: BLE001 -- continuation is best-effort
            _tool_log.warning("tool auto-continue failed: %s", exc)
    parsed = _parse_tool_turn(full, tools, parallel)
    if parsed:
        _tool_log.info("model=%s stream tool_calls=%s finish=tool_calls",
                       model_id, [c["function"]["name"] for c in parsed])
        for idx, tc in enumerate(parsed):
            yield chunk({"role": "assistant", "content": None,
                         "tool_calls": [{"index": idx, "id": tc["id"],
                                         "type": "function",
                                         "function": {"name": tc["function"]["name"],
                                                      "arguments": ""}}]})
            yield chunk({"tool_calls": [{"index": idx,
                                         "function": {"arguments": tc["function"]["arguments"]}}]})
        yield chunk({}, finish="tool_calls")
    else:
        if has_complete_tool_calls(full) and not parsed:
            _tool_log.warning("model=%s tool_call XML present but unparseable; "
                              "flushing as content", model_id)
        if shown < len(full):
            yield chunk({"content": full[shown:]})
        yield chunk({}, finish="stop")
    yield "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    err = _admin_error(request)
    if err is not None:
        return err
    err = _auth_error(request)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:
        return _openai_error("bad_request", "请求体不是合法 JSON", 400)
    if not isinstance(body, dict):
        return _openai_error("bad_request", "请求体必须是 JSON 对象", 400)
    profile, model_err = _resolve_chat_model(body)
    if model_err is not None:
        return model_err
    messages = body.get("messages") or []
    if not isinstance(messages, list) or not any(
            isinstance(m, dict) and m.get("role") == "user" and m.get("content")
            for m in messages):
        return _openai_error("bad_request", "messages 里至少要有一条 user 消息", 400)
    if not load_cookies().get("sessionid"):
        return _upstream_error()  # 401 not_logged_in
    if not is_verified():
        return _upstream_error()  # 503 upstream_not_verified
    model_id = profile["id"]
    # ── Tool calling (text simulation; see tool_calling.py) ──
    # The Doubao web chat API has no native tool_calls channel, so tools
    # are injected into the prompt as text and the model's <tool_call>
    # blocks are parsed back into OpenAI tool_calls. The loop itself is
    # client-driven, as in the OpenAI protocol: the client executes the
    # tools and sends role:tool results back, and the next request feeds
    # them to Doubao again. This branch is what makes that loop work --
    # without it, tools in the request were silently ignored and every
    # agent client stopped after round one.
    raw_tools = body.get("tools") or []
    tool_choice = body.get("tool_choice", "auto")
    has_tools = bool(raw_tools) and tool_choice != "none"
    tools: List[Dict[str, Any]] = []
    if has_tools:
        if not isinstance(raw_tools, list) or not all(
                isinstance(t, dict) and isinstance(t.get("function"), dict)
                and t["function"].get("name") for t in raw_tools):
            return _openai_error(
                "bad_request",
                "tools 必须是 [{type: 'function', function: {name, description, parameters}}] 列表",
                400)
        tools = [t for t in raw_tools if t.get("type", "function") == "function"]
        if not tools:
            return _openai_error("bad_request", "tools 里没有 type=function 的工具", 400)
        rounds_in = sum(1 for m in messages
                        if isinstance(m, dict) and m.get("role") == "tool")
        _tool_log.info("model=%s tools=%s tool_choice=%r tool_rounds_in_history=%d",
                       model_id, _tool_names(tools), tool_choice, rounds_in)
    try:
        if has_tools:
            tool_messages = [{"role": "user",
                              "content": _build_tool_prompt(messages, tools, tool_choice)}]
            if body.get("stream"):
                return StreamingResponse(
                    _chat_stream_sse_tools(model_id, tool_messages, profile, tools,
                                           body.get("parallel_tool_calls")),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            client = DoubaoClient(load_cookies(), load_session_params())
            text = await _tool_turn_text(client, tool_messages, profile,
                                         model_id, tools)
            parsed = _parse_tool_turn(text, tools, body.get("parallel_tool_calls"))
            if parsed:
                _tool_log.info("model=%s tool_calls=%s finish=tool_calls",
                               model_id, [c["function"]["name"] for c in parsed])
                return _openai_tool_response(
                    model_id, strip_tool_call_blocks(text), parsed)
            _tool_log.info("model=%s tools sent but no call parsed; finish=stop",
                           model_id)
            return _openai_response(model_id, text)
        if body.get("stream"):
            return StreamingResponse(
                _chat_stream_sse(model_id, messages, profile),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        client = DoubaoClient(load_cookies(), load_session_params())
        text = await client.chat_completion(messages, profile)
        return _openai_response(model_id, text)
    except UpstreamError as exc:
        return _openai_error("upstream_error", str(exc), 502)
    except Exception as exc:  # httpx timeouts etc. -- surface, never fake
        return _openai_error("upstream_error", f"上游调用失败：{type(exc).__name__}: {exc}", 502)


@app.post("/v1/session/verify")
async def session_verify(request: Request):
    """Verify the stored session with one minimal real upstream call.

    Sends "hi" to the default fast model (doubao, need_login false) and
    marks the session verified only when upstream returns a real 200 SSE
    reply. No production credential is used here: only the session already
    stored on this deployment. On failure the session stays unverified.
    """
    err = _admin_error(request)
    if err is not None:
        return err
    err = _auth_error(request)
    if err is not None:
        return err
    if not load_cookies().get("sessionid"):
        return _upstream_error()  # 401 not_logged_in
    try:
        body = await request.json()
    except Exception:
        body = {}
    model_id = (body or {}).get("model") or "doubao"
    profile, model_err = _resolve_chat_model({"model": model_id})
    if model_err is not None:
        return model_err
    try:
        client = DoubaoClient(load_cookies(), load_session_params())
        text = await client.chat_completion(
            [{"role": "user", "content": "hi"}], profile, timeout_s=60.0)
    except UpstreamError as exc:
        return _openai_error("upstream_error",
                             f"上游验证失败，会话仍未验证：{exc}", 502)
    except Exception as exc:
        return _openai_error("upstream_error",
                             f"上游验证失败，会话仍未验证：{type(exc).__name__}: {exc}", 502)
    mark_verified()
    return {"verified": True, "model": model_id,
            "reply_preview": text[:200],
            "note": "已验证：上游真实返回 200。此后聊天走上游，不再报 503。"}


@app.post("/v1/images/generations")
async def images_generations(request: Request):
    return _upstream_stub(request)


@app.post("/v1/images/edits")
async def images_edits(request: Request):
    return _upstream_stub(request)


@app.post("/v1/videos/generations")
async def videos_generations(request: Request):
    return _upstream_stub(request)


@app.post("/v1/audio/generations")
async def audio_generations(request: Request):
    return _upstream_stub(request)


@app.post("/v1/files")
async def files_upload(request: Request):
    return _upstream_stub(request)


@app.get("/v1/files/download")
async def files_download(request: Request):
    return _upstream_stub(request)


@app.post("/v1/images/upload")
async def images_upload(request: Request):
    return _upstream_stub(request)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("DOUBAO_HOST", "127.0.0.1"),
                port=int(os.environ.get("DOUBAO_PORT", "8793")))
