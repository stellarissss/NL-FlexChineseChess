"""房间租约（一进程一桌）。

设计约束来自真实使用场景，而不是「加个锁」：

1. **绝不出现「房间没人却进不去」**——租约只存内存，进程重启即清零；同时用
   主动释放（页面关闭 beacon）+ 心跳续租 + 闲置 TTL 三重兜底，任何一条失效都还有
   另外两条，最坏情况 10 分钟后必定可进。
2. **绝不出现「两人同时挤进同一间」**——抢占逻辑是纯同步代码，临界区内没有 await，
   单事件循环下不可分割；跨线程也有 threading.Lock 兜底。
3. **同一 IP 的多个标签页 = 同一个人**——不互相踢，共坐一桌（家庭/校园 NAT 的现实）。
   额外用客户端指纹 cid 兜底：IP 变了（IPv6 隐私地址轮换/切网）但 cid 未变，仍认作本人。
4. **令牌房间**——签名 cookie，服务端不落明文令牌。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from core import paths, seat_registry

DEFAULT_IDLE_TTL = 600.0        # 10 分钟无操作即算离开
DEFAULT_MAX_HOLD = 6 * 3600.0   # 单次连续占用硬上限，防止长期霸占
COOKIE_NAME = "chess_room"
COOKIE_DAYS = 15                # 与日志保留期一致


# ═══════════════════════════════════════════════════════════
# 工具
# ═══════════════════════════════════════════════════════════

def mask_ip(ip: str) -> str:
    """给旁观者看的持有者提示，不泄露完整 IP。"""
    if not ip:
        return "unknown"
    if ":" in ip:
        return ":".join(ip.split(":")[:3]) + "::"
    parts = ip.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.*.*"
    return ip[:8] + "…"


def token_slug(token: str) -> str:
    """令牌 → 可做文件名的稳定标识（保留可读前缀 + 哈希后缀防碰撞）。"""
    keep = "".join(c if (c.isalnum() or c in "-_") else "_" for c in token)[:12]
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:6]
    return f"{keep}_{digest}"


def client_ip_from(headers: Dict[str, str], fallback: str = "") -> str:
    for k in ("x-real-ip", "x-forwarded-for"):
        v = headers.get(k) or ""
        if v.strip():
            return v.split(",")[0].strip()
    return fallback


# ═══════════════════════════════════════════════════════════
# 租约
# ═══════════════════════════════════════════════════════════

@dataclass
class Lease:
    ip: str
    cid: str
    since: float
    last_active: float
    ua: str = ""
    token: Optional[str] = None
    hits: int = 0
    gen: int = 0          # 每次 enter 递增；迟到的旧页面 beacon 靠它对不上号

    def snapshot(self, now: float, idle_ttl: float) -> Dict[str, Any]:
        return {
            "ip": mask_ip(self.ip),
            "since": int(self.since),
            "held_for": max(0, int(now - self.since)),
            "idle_for": max(0, int(now - self.last_active)),
            "idle_left": max(0, int(idle_ttl - (now - self.last_active))),
            "hits": self.hits,
            "gen": self.gen,
        }


class RoomGuard:
    """单实例的房间占用管理。所有方法都是同步的，可在 async 里安全调用。"""

    def __init__(self) -> None:
        env = os.environ
        self.room_id = (env.get("CHESS_ROOM_ID") or "").strip()
        self.title = (env.get("CHESS_ROOM_TITLE") or "").strip()
        self.subtitle = (env.get("CHESS_ROOM_SUBTITLE") or "").strip()
        self.require_token = (env.get("CHESS_REQUIRE_TOKEN") or "").lower() in ("1", "true", "yes", "on")
        raw = env.get("CHESS_TOKENS") or ""
        self.tokens: List[str] = [t.strip() for t in raw.split(",") if t.strip()]
        self.idle_ttl = float(env.get("CHESS_IDLE_TTL") or DEFAULT_IDLE_TTL)
        self.max_hold = float(env.get("CHESS_MAX_HOLD") or DEFAULT_MAX_HOLD)

        self._lease: Optional[Lease] = None
        self._gens = 0
        # 只有配置了房间号的实例才启用租约；其余实例（如私有的 /chess0）保持原样
        self.enabled = bool(self.room_id)
        # RLock：enter()/release() 内部要复用 _status_locked()，普通 Lock 会自锁。
        self._lock = threading.RLock()
        self._secret = self._load_secret()
        self.stats = {"enters": 0, "takeovers": 0, "releases": 0, "expired": 0}

    # ── 签名 ──
    def _load_secret(self) -> bytes:
        p = paths.RUNTIME_DIR / ".room_secret"
        try:
            if p.exists():
                return p.read_bytes()
            s = secrets.token_bytes(32)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(s)
            try:
                os.chmod(p, 0o600)
            except Exception:
                pass
            return s
        except Exception:
            return hashlib.sha256(str(paths.RUNTIME_DIR).encode()).digest()

    def _sign(self, slug: str) -> str:
        mac = hmac.new(self._secret, slug.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
        return f"{slug}.{mac}"

    def cookie_for(self, token: str) -> str:
        return self._sign(token_slug(token))

    def token_from_cookie(self, raw: str) -> Optional[str]:
        """校验签名 cookie 并反查令牌明文。"""
        if not raw or "." not in raw:
            return None
        slug, _, mac = raw.rpartition(".")
        if not slug or not mac:
            return None
        expect = hmac.new(self._secret, slug.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(mac, expect):
            return None
        for t in self.tokens:
            if token_slug(t) == slug:
                return t
        return None

    def check_token(self, token: Optional[str]) -> bool:
        if not self.require_token:
            return True
        if not token:
            return False
        for t in self.tokens:
            if hmac.compare_digest(t, token):
                return True
        return False

    # ── 租约内部 ──
    @staticmethod
    def _same(lease: Lease, ip: str, cid: str) -> bool:
        """认人规则：指纹为准，只有租约本身没留指纹时才退回 IP。

        为什么不是「IP 或指纹任一相同」：同一间教室/办公室的人共用出口 IP，
        放宽到 IP 就等于「谁都能进」——正是要防的「同时挤进多人」。
        指纹由前端生成并镜像到 cookie，正常浏览器一定有；没有指纹的请求
        （curl、禁 cookie 的客户端）只能拿到一张空的租约，靠 IP 认。
        """
        if lease.cid:
            return bool(cid) and cid == lease.cid
        return bool(ip) and lease.ip == ip

    def _expire_if_due(self, now: float) -> bool:
        l = self._lease
        if not l:
            return False
        if now - l.last_active > self.idle_ttl or now - l.since > self.max_hold:
            self._lease = None
            self.stats["expired"] += 1
            # 座位登记跟着过期：不能让「10 分钟闲置」只释放租约、
            # 却把用户名下的座位记录留成孤儿，挡着 TA 进别的房间。
            if l.cid:
                seat_registry.release(l.cid, self.room_id)
            return True
        return False

    # ── 对外 ──
    def _status_locked(self, now: float, ip: str, cid: str, token: Optional[str]) -> Dict[str, Any]:
        """调用方必须已持有 _lock（enter 内部也要用，不能重复取锁）。"""
        self._expire_if_due(now)
        l = self._lease
        base: Dict[str, Any] = {
            "room": self.room_id,
            "title": self.title,
            "subtitle": self.subtitle,
            "require_token": self.require_token,
            "authorized": self.check_token(token) if self.require_token else True,
            "idle_ttl": int(self.idle_ttl),
            "server_time": int(now),
        }
        if not l:
            base.update({"state": "free", "holder": None})
            return base
        mine = self._same(l, ip, cid)
        base.update({"state": "yours" if mine else "occupied",
                     "holder": l.snapshot(now, self.idle_ttl)})
        return base

    def status(self, ip: str, cid: str, token: Optional[str]) -> Dict[str, Any]:
        with self._lock:
            return self._status_locked(time.time(), ip, cid, token)

    def enter(self, ip: str, cid: str, ua: str, token: Optional[str],
              force: bool = False) -> Dict[str, Any]:
        """抢占/续占。返回 ok=False 时附带 reason。

        跨进程约束（seat_registry）：一个指纹同一时刻只能占一张桌子。
        - 已在别的房间占座 → 拒绝（reason=seat_held），除非 force=True
          表示「把座位挪过来」；
        - 本桌坐稳后立刻改写登记；旧桌的实例会在下一次 touch 时发现
          座位已被移走，自动让出。
        """
        now = time.time()
        with self._lock:
            expired = self._expire_if_due(now)
            if self.require_token and not self.check_token(token):
                return {"ok": False, "reason": "need_token",
                        "status": self._status_locked(now, ip, cid, token)}
            # 登记预检放在抢租约之前：如果用户在别处占着座又不肯转移，
            # 这里就不能先把本桌租约发出去，否则会同时坐两桌。
            if cid and not force:
                held = seat_registry.current(cid)
                if held and held != self.room_id:
                    return {"ok": False, "reason": "seat_held", "held_room": held,
                            "status": self._status_locked(now, ip, cid, token)}
            l = self._lease
            if l is None:
                self._gens += 1
                self._lease = Lease(ip=ip, cid=cid, since=now, last_active=now,
                                    ua=ua[:160], token=token, hits=1,
                                    gen=self._gens)
                self.stats["enters"] += 1
                if expired:
                    self.stats["takeovers"] += 1
                if cid:
                    seat_registry.claim(cid, self.room_id, self.idle_ttl)
                return {"ok": True, "fresh": True,
                        "status": self._status_locked(now, ip, cid, token)}
            if self._same(l, ip, cid):
                l.last_active = now
                l.hits += 1
                self._gens += 1
                l.gen = self._gens
                # 认下的身份要跟着更新，否则换网/换标签页后下一次就认不出来了
                if ip and ip != l.ip:
                    l.ip = ip
                if cid and cid != l.cid:
                    l.cid = cid
                if token:
                    l.token = token
                if cid:
                    seat_registry.claim(cid, self.room_id, self.idle_ttl)
                return {"ok": True, "fresh": False,
                        "status": self._status_locked(now, ip, cid, token)}
            return {"ok": False, "reason": "occupied",
                    "status": self._status_locked(now, ip, cid, token)}

    def touch(self, ip: str, cid: str) -> bool:
        """任何真实操作都续租（只对持有者生效，旁观者无法蹭热度）。

        续租同时校验跨进程座位登记：登记显示这个指纹已在别的房间重新
        占座（用户点了「挪座位」或在那边刷新进入），本桌座位即刻失效——
        这是「一人一桌」在旧桌这侧的执行点。
        """
        now = time.time()
        with self._lock:
            self._expire_if_due(now)
            l = self._lease
            if l and self._same(l, ip, cid):
                if cid:
                    prev = seat_registry.renew(cid, self.room_id, self.idle_ttl)
                    if prev is not None:
                        self._lease = None
                        self.stats["seat_moved"] = self.stats.get("seat_moved", 0) + 1
                        return False
                l.last_active = now
                l.hits += 1
                return True
            return False

    def release(self, ip: str, cid: str, gen: Optional[int] = None) -> bool:
        with self._lock:
            l = self._lease
            if l and self._same(l, ip, cid):
                # 迟到的旧页面 beacon（刷新场景）不能解掉刚建立的新租约：
                # 新页面 enter 时 gen 已经变了，旧 beacon 手里的 gen 对不上号。
                if gen is not None and int(gen) != l.gen:
                    return False
                self._lease = None
                self.stats["releases"] += 1
                if l.cid:
                    seat_registry.release(l.cid, self.room_id)
                return True
            return False

    def holder_ip(self) -> str:
        l = self._lease
        return l.ip if l else ""


ROOM = RoomGuard()
