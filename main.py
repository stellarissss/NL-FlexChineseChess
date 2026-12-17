"""NL-FlexChineseChess · 免鉴权单用户版 FastAPI 入口。

这是面向本地 / 自建服务器的精简发行版：
- 去掉了原线上多实例部署的「大厅主页 + 访客令牌 + IP 独占座位 + 门禁页」机制；
- 保留全部核心：棋局引擎、活动规则/机制、AI Agent 现场改棋规、事件流与诊断。

设计约定（Single Source of Truth）：
- 代码（可被 Agent 热改写）位于应用根目录；Agent 在 staging 构建目录修改，
  经 validate 验收后通过 active.json 指针热发布，即时生效。
- 对局状态位于 runtime/state/，与代码分离，发布不丢局面。
- DeepSeek 密钥只从环境变量 DEEPSEEK_API_KEY 或 config.json 读取，仓库不含任何密钥。
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# 代码根可被 CHESS_CODE_ROOT 覆盖（每房独立仓库构建）；未设置时保持历史推导。
# 注入顺序确保 core/agent 从代码根而非 run.py 所在的共享 root 加载。
_CODE_ROOT_ENV = os.environ.get("CHESS_CODE_ROOT")
APP_ROOT = Path(_CODE_ROOT_ENV).resolve() if _CODE_ROOT_ENV else Path(__file__).resolve().parent
for _p in (APP_ROOT, APP_ROOT / "core", APP_ROOT / "agent"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, StreamingResponse)
from pydantic import BaseModel

from core import paths
from core.access_log import ACCESS
from core.client_diag import CLIENT_DIAG
from core.engine import ActionError
from core.meter import METER
from core.room import COOKIE_NAME, ROOM, client_ip_from, token_slug
from core.state import SESSION

APP_VERSION = "4.2.2"

app = FastAPI(title="NL-FlexChineseChess", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

# V3-06：v3 主干不再加载任何缓存插件（cache_pool 仅作 v2 备份留在服务器侧）。
# 启动侧不 import importlib、不注册缓存路由；os/sys 仍用于代码根注入与主服务逻辑。


# ═══════════════════════════════════════════════════════════
# 房间占座（V3-09B 从历史完整 build 移植）
# 「免鉴权」= 免登录令牌（room1/2），绝不等于「免占座」。
# 一人一桌由 ROOM 内存租约 + seat_registry 跨进程登记共同保证。
# ═══════════════════════════════════════════════════════════

COOKIE_PATH = os.environ.get("CHESS_COOKIE_PATH") or "/"
COOKIE_DAYS = 15

# 这些接口不需要令牌（大厅要能探活，页面要能引导）
_TOKEN_FREE = {
    "/api/room/status", "/api/room/enter", "/api/room/heartbeat",
    "/api/room/release", "/api/room/info", "/api/client_log",
    "/api/game/meta", "/api/apikey/status",
}
# 这些接口不续租（大厅轮询不能替房间里的人「假装还在」）
_NO_TOUCH = {"/api/room/status", "/api/room/info", "/api/client_log",
             "/api/logs/tokens"}
# 房间自身的控制接口不受「必须是持有者」约束（否则连进门都会被自己拦住）
_LEASE_EXEMPT = _TOKEN_FREE | _NO_TOUCH


def _ctx(request: Request):
    """解出这次请求的身份：来源 IP、客户端指纹、令牌明文。"""
    ip = client_ip_from(dict(request.headers),
                        request.client.host if request.client else "")
    cid = (request.headers.get("x-chess-cid") or "").strip()[:64]
    if not cid:
        # 整页请求带不了自定义头，靠前端镜像的 cookie 认人（换 IP 不掉座）
        cid = (request.cookies.get("chess_cid") or "").strip()[:64]
    token = ROOM.token_from_cookie(request.cookies.get(COOKIE_NAME, ""))
    if not token:
        token = (request.headers.get("x-chess-token") or "")[:64] or None
    return ip, cid, token


def _now_iso() -> str:
    from datetime import datetime
    d = datetime.now()
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}"


async def _json_body(request: Request):
    """只读小体积 JSON 请求体用于诊断（Starlette 会缓存，下游仍可解析）。"""
    if "json" not in (request.headers.get("content-type") or ""):
        return None
    try:
        raw = await request.body()
        if not raw:
            return None
        if len(raw) > 8192:
            return {"_truncated_bytes": len(raw)}
        return json.loads(raw)
    except Exception as e:
        return {"_parse_error": str(e)}


async def _peek_json(response, limit: int = 262144):
    """读一份 JSON 响应体用于日志，再把完整的流回放给客户端。

    流式响应（SSE）与非 JSON 一律跳过——绝不能为了记日志破坏响应。
    """
    ctype = response.headers.get("content-type", "")
    if "application/json" not in ctype:
        return None, response
    it = getattr(response, "body_iterator", None)
    if it is None:
        return None, response
    chunks, total = [], 0
    async for chunk in it:
        b = chunk if isinstance(chunk, bytes) else str(chunk).encode()
        total += len(b)
        chunks.append(b)
        if total > limit:
            break
    if total > limit:       # 太大：放弃记录，但把剩余流原样转给客户端
        async for chunk in it:
            chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode())
        body = b"".join(chunks)

        async def replay_big():
            yield body
        response.body_iterator = replay_big()
        return None, response
    body = b"".join(chunks)

    async def replay():
        yield body
    response.body_iterator = replay()
    try:
        return json.loads(body), response
    except Exception:
        return {"_raw": body[:800].decode("utf-8", "replace")}, response


def _slim(payload):
    """成功响应只留「能定位问题」的骨架；失败响应保留全量，方便复现现场。"""
    if not isinstance(payload, dict):
        return payload
    bs = payload.get("board_state")
    if not isinstance(bs, dict):
        return payload
    hist = bs.get("move_history") or []
    out = dict(payload)
    out["board_state"] = {
        "current_turn": bs.get("current_turn"),
        "game_status": bs.get("game_status"),
        "piece_count": len(bs.get("pieces") or []),
        "move_count": len(hist),
        "last_moves": hist[-4:],
    }
    return out


@app.middleware("http")
async def diag_middleware(request: Request, call_next):
    """纯诊断中间件：无令牌、无门禁，只记录异常与耗时到前端诊断日志。"""
    if request.method == "OPTIONS":
        return await call_next(request)
    ip = request.client.host if request.client else ""
    t0 = time.perf_counter()
    try:
        return await call_next(request)
    except Exception as e:
        import traceback
        await asyncio.to_thread(CLIENT_DIAG.write, ip, {
            "t": _now_iso(), "kind": "crash", "method": request.method,
            "path": request.url.path, "error": f"{type(e).__name__}: {e}",
            "trace": traceback.format_exc()[-3000:],
        })
        raise


@app.middleware("http")
async def room_guard(request: Request, call_next):
    """占座门禁：只管 /api/*，静态资源与大厅探活不受影响。

    与 diag_middleware 共存：本中间件只做「请求前置拦截 + ACCESS 日志」，
    异常依旧向上抛给 diag_middleware 记录崩溃，二者互不吞异常。
    """
    if request.method == "OPTIONS":
        return await call_next(request)

    path = request.url.path
    ip, cid, token = _ctx(request)

    # 1) 令牌房间门禁：除白名单外的所有 /api/* 都要有效令牌
    if ROOM.require_token and path.startswith("/api/") and path not in _TOKEN_FREE:
        if not ROOM.check_token(token):
            return JSONResponse(
                {"success": False, "need_token": True, "error": "需要访客令牌"},
                status_code=401)

    # 2) 房间里的接口只对持有者开放，读也不给：没有座位就不该看到这桌棋。
    #    —— 这是「房间不会同时挤进多人」的最后一道闸，必须在执行前拦，不能事后补。
    if ROOM.enabled and path.startswith("/api/") and path not in _LEASE_EXEMPT:
        if not ROOM.touch(ip, cid):
            ACCESS.log(token, {"t": _now_iso(), "kind": "session",
                               "event": "write_rejected" if request.method != "GET"
                                        else "read_rejected",
                               "path": path, "ip": ip, "cid": cid[:12]})
            return JSONResponse(
                {"success": False, "room_lost": True,
                 "error": "房间已释放，请重新进入"}, status_code=409)

    logging = ACCESS.enabled and bool(token)
    t0 = time.perf_counter()
    req_snapshot = await _json_body(request) if logging else None

    try:
        response = await call_next(request)
    except Exception as e:
        if logging:
            import traceback
            ACCESS.log(token, {
                "t": _now_iso(), "kind": "crash", "method": request.method,
                "path": path, "ip": ip, "cid": cid[:12],
                "req": req_snapshot, "error": f"{type(e).__name__}: {e}",
                "trace": traceback.format_exc()[-4000:],
            })
        raise

    dur = (time.perf_counter() - t0) * 1000
    resp_snapshot = None
    if logging and path.startswith("/api/"):
        resp_snapshot, response = await _peek_json(response)

    if logging:
        ok = response.status_code < 400 and not (isinstance(resp_snapshot, dict)
                                                and resp_snapshot.get("success") is False)
        ACCESS.log(token, {
            "t": _now_iso(), "kind": "http",
            "method": request.method, "path": path,
            "query": (str(request.url.query) or "")[:300],
            "status": response.status_code, "ms": round(dur, 1),
            "ip": ip, "cid": cid[:12],
            "ua": (request.headers.get("user-agent") or "")[:220],
            "ref": (request.headers.get("referer") or "")[:200],
            "game": SESSION.game_id, "build": str(SESSION.build_dir.name),
            "req": req_snapshot,
            "resp": _slim(resp_snapshot) if ok else resp_snapshot,
        })
    return response


@app.on_event("startup")
async def _on_startup():
    await ACCESS.start()
    if ROOM.room_id or ROOM.require_token:
        print(f"[room] id={ROOM.room_id or '-'} token={ROOM.require_token} "
              f"idle_ttl={ROOM.idle_ttl:.0f}s log={ACCESS.enabled}")
    asyncio.create_task(_realtime_loop())


# ═══════════════════════════════════════════════════════════
# 实时机制主循环
#
# 引擎实现 tick(state, now) 并在 manifest 声明 capabilities.realtime 后，
# 这里按 tick_hz 驱动它（冷却、计时、自动移动…）。两道门控避免空转：
#   1) 只有声明了实时能力的引擎才驱动；
#   2) 最近 15 分钟无人访问就不推进（轮询 /api/state 会保持活跃）。
# 落盘按 2s 节流：实时推进丢两秒无所谓，别把磁盘写爆。
# ═══════════════════════════════════════════════════════════

IDLE_TICK_WINDOW = 900.0
SAVE_THROTTLE = 2.0


def _tick_once() -> bool:
    """驱动一次实时推进；返回是否真的改了局面。"""
    caps = SESSION.capabilities()
    rt = caps.get("realtime")
    if not rt:
        return False
    if (SESSION.state.get("game_status") or {}).get("state") == "ended":
        return False
    now = time.time()
    if now - SESSION.last_activity > IDLE_TICK_WINDOW:
        return False
    try:
        hz = float((rt or {}).get("tick_hz") or 1.0)
    except Exception:
        hz = 1.0
    interval = 1.0 / max(0.2, min(hz, 10.0))
    if now - SESSION.last_tick < interval:
        return False
    SESSION.last_tick = now
    fn = getattr(SESSION.engine, "tick", None)
    if not fn:
        return False
    try:
        try:
            changed = bool(fn(SESSION.state, now))
        except TypeError:
            changed = bool(fn(SESSION.state))
    except Exception:
        import traceback
        traceback.print_exc()
        return False
    if changed:
        SESSION.save(min_interval=SAVE_THROTTLE)
    return changed


async def _realtime_loop():
    while True:
        try:
            await asyncio.sleep(0.25)
            _tick_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            import traceback
            traceback.print_exc()
            await asyncio.sleep(1.0)


def _active_root() -> Path:
    return SESSION.build_dir


# ═══════════════════════════════════════════════════════════
# 房间端点（V3-09B）：大厅探活 / 占座 / 心跳 / 释放
# ═══════════════════════════════════════════════════════════

def _decorate(st: Dict[str, Any]) -> Dict[str, Any]:
    """给房间状态补上棋种信息，大厅据此显示「这间房在下什么」。"""
    st["game"] = SESSION.game_id
    st["game_name"] = (SESSION.manifest or {}).get("name") or SESSION.game_id
    return st


class RoomEnterReq(BaseModel):
    token: Optional[str] = None
    cid: Optional[str] = None
    force: bool = False      # True = 「把我在别处的座位挪过来」


class RoomReleaseReq(BaseModel):
    cid: Optional[str] = None
    gen: Optional[int] = None


@app.get("/api/room/info")
async def room_info(request: Request):
    ip, cid, token = _ctx(request)
    return {"success": True, "status": _decorate(ROOM.status(ip, cid, token)),
            "stats": ROOM.stats}


@app.get("/api/room/status")
async def room_status(request: Request):
    """大厅探活用：只读，不抢占也不续租。"""
    ip, cid, token = _ctx(request)
    return {"success": True, "status": _decorate(ROOM.status(ip, cid, token))}


@app.post("/api/room/enter")
async def room_enter(request: Request, payload: Optional[RoomEnterReq] = None):
    ip, cid, cookie_token = _ctx(request)
    body_token = ((payload.token if payload else "") or "").strip()
    token = body_token or cookie_token

    if ROOM.require_token and not ROOM.check_token(token):
        ACCESS.log(token, {"t": _now_iso(), "kind": "session", "event": "denied",
                           "reason": "bad_token", "ip": ip, "cid": cid[:12],
                           "token_hint": (body_token[:4] + "…") if body_token else ""})
        return JSONResponse({"success": False, "need_token": True,
                             "error": "访客令牌无效"}, status_code=401)

    res = ROOM.enter(ip, cid, request.headers.get("user-agent") or "", token,
                     force=bool(payload.force) if payload else False)
    body = {"success": res["ok"], "fresh": res.get("fresh", False),
            "reason": res.get("reason"), "status": _decorate(res["status"])}
    if not res["ok"]:
        if res.get("reason") == "seat_held":
            body["held_room"] = res.get("held_room")
            body["error"] = f"你已在 ROOM_{res.get('held_room', '?')} 占座"
        else:
            body["error"] = ("房间正在使用中" if res.get("reason") == "occupied"
                             else "无法进入房间")
    resp = JSONResponse(body, status_code=200 if res["ok"] else 409)
    if body_token and ROOM.check_token(body_token):
        resp.set_cookie(COOKIE_NAME, ROOM.cookie_for(body_token),
                        max_age=COOKIE_DAYS * 86400, path=COOKIE_PATH,
                        httponly=True, samesite="lax")
    ACCESS.log(token, {"t": _now_iso(), "kind": "session",
                       "event": "enter" if res["ok"] else "blocked",
                       "reason": res.get("reason"), "fresh": res.get("fresh"),
                       "ip": ip, "cid": cid[:12]})
    return resp


@app.post("/api/room/heartbeat")
async def room_heartbeat(request: Request):
    ip, cid, token = _ctx(request)
    held = ROOM.touch(ip, cid)
    return {"success": True, "held": held,
            "status": _decorate(ROOM.status(ip, cid, token))}


@app.post("/api/room/release")
async def room_release(request: Request, payload: Optional[RoomReleaseReq] = None):
    """页面关闭时用 sendBeacon 调用，让房间立即腾出来。

    payload.gen 是这次占座的代数：刷新时旧页面的 beacon 可能比新页面的
    enter 更晚到达，没有这个校验就会把刚坐下的新租约解掉。
    """
    ip, cid, token = _ctx(request)
    gen = payload.gen if payload else None
    freed = ROOM.release(ip, cid, gen)
    ACCESS.log(token, {"t": _now_iso(), "kind": "session",
                       "event": "release", "freed": freed, "gen": gen,
                       "ip": ip, "cid": cid[:12]})
    return {"success": True, "released": freed}


@app.post("/api/client_log")
async def client_log(request: Request):
    """前端诊断上报：无令牌、无门禁，写入本地诊断日志，失败也不影响请求。"""
    ip = request.client.host if request.client else ""
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            payload = {"value": payload}
    except Exception:
        raw = await request.body()
        payload = {"raw": raw[:600].decode("utf-8", "replace")}
    payload.pop("t", None)
    entry = {"t": _now_iso(), "kind": "client", "ip": ip,
             "game": SESSION.game_id, "build": str(SESSION.build_dir.name)}
    entry.update(payload)
    await asyncio.to_thread(CLIENT_DIAG.write, ip, entry)
    return {"success": True}


# ═══════════════════════════════════════════════════════════
# 静态资源与核心棋局 API（与线上服务完全一致的真源）
# ═══════════════════════════════════════════════════════════

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    p = _active_root() / "static" / "index.html"
    if not p.exists():
        p = APP_ROOT / "static" / "index.html"
    html = p.read_text(encoding="utf-8")
    html = html.replace("{{VERSION}}", APP_VERSION)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/index.html", response_class=HTMLResponse)
async def index_alias(request: Request):
    return await index(request)


@app.get("/static/{path:path}")
async def static_file(path: str):
    # 入口页只走 "/"（那里会注入版本号）。/static/index.html 直接请求会绕过
    # 版本注入，且算出来的 api-base 可能不对，因此不单独提供。
    if path.lower().endswith((".html", ".htm")):
        return PlainTextResponse("not found", status_code=404)
    root = (_active_root() / "static").resolve()
    target = (root / path).resolve()
    if not str(target).startswith(str(root)) or not target.exists():
        target = (APP_ROOT / "static" / path).resolve()
    if not target.exists() or not target.is_file():
        return PlainTextResponse("not found", status_code=404)
    ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return FileResponse(target, media_type=ctype,
                        headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/api/game/web/{name}")
async def game_web(name: str):
    """游戏自带的前端扩展（js/css），由 Agent 生成。"""
    base = (_active_root() / "games" / SESSION.game_id / "web").resolve()
    target = (base / name).resolve()
    if not str(target).startswith(str(base)) or not target.exists():
        return PlainTextResponse("", status_code=200,
                                 headers={"Content-Type": "text/plain; charset=utf-8"})
    ctype = mimetypes.guess_type(str(target))[0] or "text/plain"
    return FileResponse(target, media_type=ctype,
                        headers={"Cache-Control": "no-store"})


# ═══════════════════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════════════════

class MoveRequest(BaseModel):
    piece_id: Optional[str] = None
    to: Optional[List[int]] = None
    type: str = "move"
    # 异步/多方同时可动时，客户端可显式声明是哪一方在动；缺省按当前回合
    side: Optional[str] = None


class DifficultyRequest(BaseModel):
    difficulty: str


class StopMechanismRequest(BaseModel):
    mechanism_type: str
    side: str


class SetApiKey(BaseModel):
    api_key: str


class AgentCommand(BaseModel):
    command: str


# ═══════════════════════════════════════════════════════════
# 棋局 API
# ═══════════════════════════════════════════════════════════

@app.get("/api/game/meta")
async def game_meta():
    return {"success": True, "meta": SESSION.meta(), "version": APP_VERSION,
            "interaction": getattr(SESSION.engine, "interaction", "move"),
            "capabilities": SESSION.capabilities(),
            "actable_sides": SESSION.actable_sides(),
            "ai_sides": SESSION.ai_sides(), "rev": SESSION.state_rev}


@app.get("/api/config/all")
async def get_all_configs():
    SESSION.touch()
    data = dict(SESSION.configs)
    data["board_state"] = SESSION.state
    data["capabilities"] = SESSION.capabilities()
    data["actable_sides"] = SESSION.actable_sides()
    data["ai_sides"] = SESSION.ai_sides()
    data["rev"] = SESSION.state_rev
    return data


@app.get("/api/config/{name}")
async def get_config(name: str):
    if name not in SESSION.configs:
        return JSONResponse({"error": "无效的配置名"}, status_code=400)
    return SESSION.configs[name]


@app.get("/api/state")
async def get_state():
    SESSION.touch()
    return {"success": True, "state": SESSION.state,
            "mechanisms": _mechanisms_summary(),
            "rev": SESSION.state_rev,
            "actable_sides": SESSION.actable_sides(),
            "ai_sides": SESSION.ai_sides(),
            "capabilities": SESSION.capabilities()}


@app.get("/api/check_status")
async def get_check_status():
    """将军状态：被将军的一方 -> True。只做提示，不做走子拦截。

    自由度模式下送将禁手已关闭，走子不受将军约束；
    此接口供前端把被将军一方的将/帅标红，解将后自动恢复。
    """
    SESSION.touch()
    in_check: Dict[str, bool] = {}
    fn = getattr(getattr(SESSION, "engine", None), "rule_engine", None)
    fn = getattr(fn, "is_in_check", None)
    if fn:
        for side in sorted({p.get("side") for p in (SESSION.state.get("pieces") or [])
                            if p.get("side")}):
            try:
                in_check[side] = bool(fn(side, SESSION.state))
            except Exception:
                in_check[side] = False
    return {"success": True, "in_check": in_check, "rev": SESSION.state_rev}



def _mechanisms_summary() -> List[str]:
    fn = getattr(SESSION.engine, "mechanisms_summary", None)
    try:
        return fn(SESSION.state) if fn else []
    except Exception:
        return []


@app.post("/api/move")
async def make_move(req: MoveRequest):
    eng = SESSION.engine
    st = SESSION.state
    SESSION.touch()
    turn = st.get("current_turn", "red")

    if (st.get("game_status") or {}).get("state") == "ended":
        return {"success": False, "message": "游戏已结束"}

    # 谁在动：异步规则下可行动方可能不止一个，优先采用客户端声明且被引擎认可的一方
    sides = SESSION.actable_sides()
    side = req.side if req.side in sides else (turn if turn in sides else (sides[0] if sides else turn))

    is_player = getattr(eng, "is_player_controlled", None)
    if is_player and not is_player(st, side):
        if getattr(eng, "should_ai_move", lambda s, x: False)(st, side):
            return {"success": False, "message": "本回合由 AI 接管中，请等待 AI 走棋",
                    "ai_controlled": True, "side": side}

    if req.to is None:
        return {"success": False, "message": "缺少落点坐标 to"}
    action = {"type": req.type or "move", "piece_id": req.piece_id,
              "to": list(req.to), "side": side}
    try:
        eng.apply_action(st, action)
    except ActionError as e:
        return {"success": False, "message": str(e),
                "stale": bool(SESSION.capabilities().get("realtime")
                              or SESSION.capabilities().get("randomness") == "live"),
                "rev": SESSION.state_rev}
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"success": False, "message": f"移动失败: {e}"}

    SESSION.save()
    return {"success": True, "board_state": st, "mechanisms": _mechanisms_summary(),
            "rev": SESSION.state_rev, "actable_sides": SESSION.actable_sides(),
            "ai_sides": SESSION.ai_sides()}


@app.post("/api/ai_move")
async def ai_move():
    import asyncio
    import copy
    eng = SESSION.engine
    st = SESSION.state
    SESSION.touch()
    turn = st.get("current_turn", "black")
    sides = SESSION.actable_sides()
    ai_sides = SESSION.ai_sides()
    # 异步棋种里 AI 可能不是「当前回合」那一方：优先挑真正由 AI 控制的可行动方
    side = ai_sides[0] if ai_sides else (turn if turn in sides else (sides[0] if sides else turn))

    if (st.get("game_status") or {}).get("state") == "ended":
        return {"success": False, "message": "游戏已结束"}

    # 行动点门禁：预算用尽 / 本回合被 0 步架空时不该驱动 AI 落子。
    # 否则 ai_action 返回 None 会被下面误判为「AI 无棋可走」而直接判负
    # 结束对局 —— 正是 2026-11-08 /chess1「卡住」的最后一步。
    budget = getattr(eng, "steps_remaining", None)
    if budget:
        try:
            if budget(st, side) <= 0:
                return {"success": False, "message": "本回合行动步数已用尽",
                        "rev": SESSION.state_rev,
                        "actable_sides": SESSION.actable_sides(),
                        "ai_sides": SESSION.ai_sides()}
        except Exception:
            pass

    should = getattr(eng, "should_ai_move", None)
    if should and not should(st, side):
        # 带上状态字段：前端据此把「回合已交接」对齐成正常状态，而不是卡住
        return {"success": False, "message": "不是AI回合",
                "rev": SESSION.state_rev,
                "actable_sides": SESSION.actable_sides(),
                "ai_sides": SESSION.ai_sides()}

    # AI 搜索用局面快照：实时 tick 可能在思考期间推进 state，直接传引用会让
    # 线程里的搜索与事件循环里的 tick 打架。
    snap = copy.deepcopy(st)
    try:
        # AI 搜索是 CPU 密集操作（Agent 改写的游戏可能深度更深、盘面更大），
        # 必须放线程池执行——否则会阻塞 uvicorn 事件循环，
        # AI 思考期间全站所有请求（页面/静态/其他用户）全部挂起。
        action = await asyncio.to_thread(eng.ai_action, snap, side)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"success": False, "message": f"AI 思考失败: {e}"}

    if not action:
        st["game_status"] = {"state": "ended", "winner": "red" if side == "black" else "black",
                             "win_condition": "stalemate",
                             "custom_rules_active": (st.get("game_status") or {}).get("custom_rules_active", [])}
        SESSION.save()
        return {"success": True, "board_state": st, "message": "AI无棋可走",
                "rev": SESSION.state_rev}

    action = dict(action)
    action.setdefault("side", side)
    try:
        eng.apply_action(st, action)
    except ActionError as e:
        return {"success": False, "message": str(e), "rev": SESSION.state_rev}

    SESSION.save()
    return {"success": True, "board_state": st, "ai_move": action,
            "is_random": False, "mechanisms": _mechanisms_summary(),
            "rev": SESSION.state_rev, "actable_sides": SESSION.actable_sides(),
            "ai_sides": SESSION.ai_sides()}


@app.post("/api/valid_moves")
async def valid_moves(req: MoveRequest):
    SESSION.touch()
    kwargs = {"piece_id": req.piece_id}
    if req.side:
        kwargs["side"] = req.side
    acts = SESSION.engine.legal_actions(SESSION.state, **kwargs)
    moves = [a["to"] for a in acts if a.get("to")]

    # 吃子落点：目标格站着敌方活子。前端据此把提示点画成红色并罩住被吃的棋子；
    # 引擎自己给了 capture 标记的，以引擎为准（自定义规则里「吃不掉也算吃」的也认）。
    side = req.side
    if not side and req.piece_id:
        for p in (SESSION.state.get("pieces") or []):
            if p.get("id") == req.piece_id:
                side = p.get("side")
                break
    occupied = set()
    try:
        for p in (SESSION.state.get("pieces") or []):
            if p.get("is_alive") is False:
                continue
            pos = p.get("position") or []
            if len(pos) == 2 and (not side or p.get("side") != side):
                occupied.add((int(pos[0]), int(pos[1])))
    except Exception:
        occupied = set()
    flagged = {tuple(a["to"]) for a in acts
               if a.get("to") and (a.get("capture") or a.get("captured"))}
    captures = [m for m in moves
                if (int(m[0]), int(m[1])) in occupied or (int(m[0]), int(m[1])) in flagged]
    return {"success": True, "moves": moves, "captures": captures,
            "rev": SESSION.state_rev}


@app.post("/api/undo")
async def undo():
    st = SESSION.state
    hist = st.get("move_history") or []
    if not hist:
        return {"success": False, "message": "没有可悔的棋"}

    sides = list(getattr(SESSION.engine, "sides", None) or ["red", "black"])

    def _other_side(s):
        if s in sides and len(sides) > 1:
            return sides[(sides.index(s) + 1) % len(sides)]
        return s

    steps = min(2, len(hist))
    popped = []
    for _ in range(steps):
        last = hist.pop()
        popped.append(last)
        if last.get("from") is None:
            # 落子类游戏：撤销即移除该子
            for p in st["pieces"]:
                if p["id"] == last.get("piece_id"):
                    p["is_alive"] = False
                    break
        else:
            for p in st["pieces"]:
                if p["id"] == last.get("piece_id"):
                    p["position"] = list(last["from"])
                    break
        if last.get("captured"):
            for p in st["pieces"]:
                if p["id"] == last["captured"]:
                    p["is_alive"] = True
                    break
        # 翻转类效果（黑白棋等）：落子时被翻的棋子翻回原方
        for pid in (last.get("flipped") or []):
            for p in st["pieces"]:
                if p["id"] == pid and p.get("side") in sides:
                    p["side"] = _other_side(p["side"])
                    break

    st["move_history"] = hist
    # 回合归还给被撤销那一手的一方；空局则回到起始方
    turn = next((e.get("side") for e in reversed(popped) if e.get("side") in sides), None)
    if turn is None:
        if hist:
            lastp = next((p for p in st["pieces"] if p["id"] == hist[-1].get("piece_id")), None)
            turn = _other_side(lastp.get("side")) if lastp else "red"
        else:
            turn = SESSION.engine.new_state().get("current_turn", "red")
    st["current_turn"] = turn
    ts_old = st.get("turn_steps") if isinstance(st.get("turn_steps"), dict) else {}
    st["turn_steps"] = {"side": turn,
                        "allowed": int(ts_old.get("allowed", 1) or 1), "used": 0}
    st["game_status"] = {"state": "playing", "winner": None, "win_condition": None,
                         "custom_rules_active": (st.get("game_status") or {}).get("custom_rules_active", [])}
    SESSION.save()
    return {"success": True, "board_state": st, "message": f"已悔{steps}步"}


def _clear_context_note():
    """重置棋局 / 恢复初始状态：上一轮的上下文笔记一并删除（读侧得到空串）。"""
    try:
        from agent import context_notes
        gid = None
        try:
            gid = SESSION.meta().get("id")
        except Exception:
            gid = None
        context_notes.clear_note(gid or None)
    except Exception:
        pass


@app.post("/api/restart")
async def restart():
    SESSION.reset()
    _clear_context_note()
    return {"success": True, "message": "游戏已重新开始", "board_state": SESSION.state}


@app.post("/api/reset_configs")
async def reset_configs():
    """恢复初始状态：退回出厂构建（APP_ROOT 原始代码与配置）并重开一局。

    与 /api/restart（只重开对局、保留 AI 改造）不同，这里会撤销全部 AI 改造、
    清空回滚历史，棋盘回到默认象棋。
    """
    from agent.workspace import gc, revert_to_pristine
    revert_to_pristine()
    SESSION.reload(full=True)
    SESSION.reset()
    _clear_context_note()
    gc()
    return {"success": True, "message": "已恢复初始状态（默认规则与棋子）",
            "board_state": SESSION.state}


@app.post("/api/difficulty")
async def set_difficulty(req: DifficultyRequest):
    if req.difficulty not in ["easy", "medium", "hard"]:
        return {"success": False, "message": "无效的难度"}
    rules = SESSION.configs.get("rules")
    if isinstance(rules, dict):
        rules.setdefault("ai_difficulty", {})["current"] = req.difficulty
        ai = getattr(SESSION.engine, "chess_ai", None)
        if ai:
            ai.set_difficulty(req.difficulty)
        try:
            SESSION.save_config("rules")
        except Exception:
            pass
    return {"success": True, "message": f"难度已设置为{req.difficulty}"}


@app.get("/api/mechanisms")
async def mechanisms():
    return {"success": True, "mechanisms": _mechanisms_summary(),
            "raw": SESSION.state.get("mechanisms", {})}


@app.post("/api/stop_mechanism")
async def stop_mechanism(req: StopMechanismRequest):
    st = SESSION.state
    mech = st.get("mechanisms", {}) or {}
    if req.mechanism_type in mech and isinstance(mech[req.mechanism_type], list):
        if req.mechanism_type == "player_control":
            mech[req.mechanism_type] = [i for i in mech[req.mechanism_type] if i.get("side") != req.side]
        else:
            mech[req.mechanism_type] = [
                i for i in mech[req.mechanism_type]
                if not (i.get("side") == req.side and i.get("remaining", 0) != 0)
            ]
        st["mechanisms"] = mech
        SESSION.save()
    return {"success": True, "message": "机制已截停",
            "mechanisms": _mechanisms_summary(), "board_state": st}


@app.get("/api/token_stats")
async def token_stats():
    d = METER.snapshot()
    return {
        "total_tokens": d.get("total_tokens", 0),
        "today_tokens": d.get("today", 0),
        "total_calls": d.get("calls", 0),
        # DeepSeek-V4.1-Flash 官方价目（分高峰/空闲），单位：元（CNY）
        "estimated_cost_cny": round(d.get("cost", 0.0), 6),
        "cost_currency": "CNY",
        "peak_now": bool(d.get("peak")),
        "cached_tokens": d.get("cached_tokens", 0),
        "cache_hit_rate": d.get("cache_hit_rate", 0.0),
        "prompt_tokens": d.get("prompt_tokens", 0),
        "completion_tokens": d.get("completion_tokens", 0),
    }


@app.post("/api/apikey")
async def set_api_key(req: SetApiKey):
    # 服务端已托管密钥时，禁止访客覆盖，避免把线上对局改坏
    from core.ai_config import get_api_key as _gk
    if _gk():
        return {"success": False, "message": "服务器已托管密钥，无需设置"}
    os.environ["DEEPSEEK_API_KEY"] = req.api_key.strip()
    from core.ai_config import reload_config
    reload_config()
    return {"success": True, "message": "API密钥已设置"}


@app.get("/api/apikey/status")
async def api_key_status():
    from core.ai_config import get_api_key
    return {"has_key": bool(get_api_key())}


@app.get("/api/logs")
async def logs(count: int = 20):
    from agent.runtime import AGENT
    return {"logs": AGENT.recent_logs(count)}


@app.get("/api/thinking_status")
async def thinking_status():
    from agent.runtime import AGENT
    return AGENT.status()


@app.post("/api/clear_logs")
async def clear_logs():
    from agent.runtime import AGENT
    AGENT.clear_logs()
    return {"success": True, "message": "日志已清空"}


# ═══════════════════════════════════════════════════════════
# Agent API
# ═══════════════════════════════════════════════════════════

@app.post("/api/agent/command")
async def agent_command(req: AgentCommand):
    from agent.runtime import AGENT
    try:
        return await AGENT.start(req.command, SESSION)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"success": False, "type": "error", "message": f"Agent 启动失败: {e}"}


@app.get("/api/agent/status")
async def agent_status(since: int = 0, job_id: str = ""):
    from agent.runtime import AGENT
    st = AGENT.status(since)
    # 发布代码改动会重启进程，内存状态归零；此时用落盘结果把前端接上
    if st.get("state") == "idle" and job_id:
        rec = AGENT.restore(job_id)
        if rec:
            st.update({
                "state": rec.get("state") or "done",
                "job_id": rec.get("job_id"),
                "summary": rec.get("summary") or "",
                "error": rec.get("error") or "",
                "game": rec.get("game") or st.get("game"),
                "phase": rec.get("phase") or "",
                "finished_at": rec.get("finished_at") or 0,
                "validation": rec.get("validation") or {},
                "objective_diff": rec.get("objective_diff") or [],
                "restored": True,
            })
            st["events"] = [e for e in (rec.get("events") or []) if e.get("seq", 0) > since]
    return st


@app.get("/api/agent/events")
async def agent_events(request: Request):
    from agent.runtime import AGENT

    async def gen():
        last = 0
        while True:
            if await request.is_disconnected():
                break
            st = AGENT.status(last)
            for ev in st.get("events", []):
                last = max(last, ev.get("seq", 0))
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            if st.get("state") in ("done", "error", "cancelled"):
                yield "event: end\ndata: {}\n\n"
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/agent/cancel")
async def agent_cancel():
    from agent.runtime import AGENT
    AGENT.cancel()
    return {"success": True}


@app.post("/api/agent/undo")
async def agent_undo():
    from agent.runtime import AGENT
    # 边界：改造任务进行中时不能撤回（否则 active.json 会在任务发布前被改，
    # 任务结束后的 promote 会把栈顶指向错误基线）
    if AGENT.state == "running":
        return {"success": False, "message": "改造任务进行中，请等本次任务结束后再撤回"}
    ok, msg = AGENT.rollback_last()
    if ok:
        SESSION.reload(full=False)
    return {"success": ok, "message": msg}


@app.post("/api/undo_config")
async def undo_config():
    """兼容旧按钮：回滚到上一个构建版本。"""
    from agent.runtime import AGENT
    if AGENT.state == "running":
        return {"success": False, "message": "改造任务进行中，请等本次任务结束后再撤回"}
    ok, msg = AGENT.rollback_last()
    if ok:
        SESSION.reload(full=False)
    return {"success": ok, "message": msg if ok else "没有可撤回的修改"}


@app.post("/api/command")
async def legacy_command(req: AgentCommand):
    """兼容旧调用：等价于 Agent 改造。"""
    from agent.runtime import AGENT
    return await AGENT.start(req.command, SESSION)


@app.get("/api/games")
async def games():
    from core.engine import list_games
    return {"success": True, "games": list_games(SESSION.build_dir),
            "active": SESSION.game_id}


@app.post("/api/games/{game_id}/activate")
async def activate_game(game_id: str):
    """直接切换棋种（Agent 也会用它做快速切换）。"""
    from core.engine import load_manifest
    gdir = SESSION.build_dir / "games" / game_id
    if not (gdir / "engine.py").exists():
        return {"success": False, "message": "棋种不存在"}
    m = load_manifest(game_id, SESSION.build_dir)
    bid = "" if SESSION.build_dir == paths.APP_ROOT else SESSION.build_dir.name
    # 切棋种只改 game 字段：必须保留部署基线标记与回滚栈（旧实现整份覆盖会丢
    # baseline/history，导致之后 /api/agent/undo 直接失效或退错版本）
    info = paths.read_active()
    paths.write_active({
        "build": bid, "game": game_id, "ts": time.time(),
        "baseline": (info.get("baseline") if isinstance(info.get("baseline"), str)
                     else bid),
        "history": info.get("history") or [],
    })
    SESSION.reload(full=True)
    return {"success": True, "message": f"已切换到 {m.get('name', game_id)}", "meta": SESSION.meta()}


# ═══════════════════════════════════════════════════════════
# 兼容：RPG 代理路由
# ═══════════════════════════════════════════════════════════

class RpgApplyPatchReq(BaseModel):
    patch: list
    target: str


@app.post("/api/rpg/apply_patch")
async def rpg_apply_patch(req: RpgApplyPatchReq):
    try:
        cfg = SESSION.patch_config(req.target, req.patch)
        return {"success": True, "target": req.target, "configs": cfg}
    except Exception as e:
        return {"success": False, "message": f"应用 patch 失败: {e}"}


@app.post("/api/rpg/reset_battle")
async def rpg_reset_battle():
    SESSION.reset()
    return {"success": True, "message": "战斗已重置", "board_state": SESSION.state}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("CHESS_PORT", "9401"))
    host = os.environ.get("CHESS_HOST", "0.0.0.0")
    uvicorn.run(app, host=host, port=port, log_level="info")