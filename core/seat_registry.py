"""跨进程座位登记：一个用户（cid）同一时刻只能占一张桌子。

三个房间是三个独立进程，各自的租约（内存态）互不知情——不加这层登记，
同一个浏览器可以同时坐进 /chess1 和 /chess2。

设计取舍：

1. **共享态放文件，不放内存**——每条记录是运行时旁路目录里的一个小 JSON
   （按 cid 哈希命名），多进程并发读改写用 fcntl.flock 串行化；
2. **TTL 与房间闲置 TTL 同步**——持有者每次操作都续期，进程重启记录仍在；
   崩溃/断电留下的孤儿记录最多 idle_ttl 后自然失效，不会永久锁死真人；
3. **认指纹不认 IP**——登记键是 cid。没有指纹的客户端（curl、禁 cookie）
   无法被可靠识别，登记对它们不生效：宁可放行，也不把真人锁在门外；
4. **转移是显式的**——用户在另一间房点「把座位挪过来」才改写记录；
   旧桌那边会在下一次操作时发现座位已被移走，自动让出。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Optional

from core import paths

CLAIM_DIR = Path(os.environ.get("CHESS_CLAIM_DIR") or (paths.APP_ROOT / "runtime_claims"))


def _claim_dir() -> Path:
    CLAIM_DIR.mkdir(parents=True, exist_ok=True)
    return CLAIM_DIR


def _key(cid: str) -> str:
    return hashlib.sha1(cid.encode("utf-8")).hexdigest()[:16]


def _paths(cid: str):
    d = _claim_dir()
    base = d / (_key(cid) + ".json")
    return base, d / (_key(cid) + ".lock")


def _read(base: Path) -> Optional[dict]:
    try:
        data = json.loads(base.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("room"):
            return data
    except Exception:
        pass
    return None


def _write(base: Path, room_id: str, exp: float) -> None:
    tmp = base.with_suffix(".tmp")
    tmp.write_text(json.dumps({"room": str(room_id), "exp": exp},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, base)


def current(cid: str) -> Optional[str]:
    """这个指纹现在占着哪间房（过期视为无座）。"""
    if not cid:
        return None
    base, _ = _paths(cid)
    data = _read(base)
    if not data:
        return None
    if time.time() > float(data.get("exp") or 0):
        return None
    return str(data["room"])


def claim(cid: str, room_id: str, ttl: float) -> Optional[str]:
    """为 cid 占 room_id 这个座位，返回转移前的旧房间号（无转移返回 None）。

    原子性：flock 串行化「读旧值 → 写新值」，两个进程同时抢同一个
    指纹的座位时，后到的会看到先到的房间号并如实上报，不会互相覆盖丢信息。
    """
    if not cid:
        return None
    base, lock = _paths(cid)
    prev: Optional[str] = None
    with open(lock, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            data = _read(base)
            if data and time.time() <= float(data.get("exp") or 0):
                old = str(data["room"])
                if old != str(room_id):
                    prev = old
            _write(base, room_id, time.time() + max(60.0, ttl))
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return prev


def renew(cid: str, room_id: str, ttl: float) -> Optional[str]:
    """续期本桌座位；若指纹已在别的房间占座，只报告、不改写。

    与 claim 的区别就在冲突时的行为：claim 是「转移座位」（先到先得的
    显式动作），renew 是「例行续期」——发现座位被移走时绝不能顺手把
    登记改回本桌，否则新旧两桌会在对方的下一次续期里互相踢，死循环。
    返回值同 claim：冲突时是旧房间号，正常续期是 None。
    """
    if not cid:
        return None
    base, lock = _paths(cid)
    prev: Optional[str] = None
    with open(lock, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            data = _read(base)
            if data and time.time() <= float(data.get("exp") or 0):
                old = str(data["room"])
                if old != str(room_id):
                    return old          # 冲突：只读，不动登记
            _write(base, room_id, time.time() + max(60.0, ttl))
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return prev


def release(cid: str, room_id: str) -> bool:
    """释放座位；只删自己房间的记录，防止误删别人刚转移过去的座位。"""
    if not cid:
        return False
    base, lock = _paths(cid)
    removed = False
    with open(lock, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            data = _read(base)
            if data and str(data.get("room")) == str(room_id):
                try:
                    base.unlink()
                    removed = True
                except FileNotFoundError:
                    pass
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return removed


def sweep(max_age: float = 86400.0) -> int:
    """清掉早已过期的记录文件（避免目录无限增长），返回删除数量。"""
    n = 0
    now = time.time()
    try:
        for p in _claim_dir().glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if now > float(data.get("exp") or 0) + max_age:
                    p.unlink()
                    n += 1
            except Exception:
                continue
    except Exception:
        pass
    return n
