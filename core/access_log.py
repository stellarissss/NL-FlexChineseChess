"""访客令牌的操作日志（内测通道专用）。

目标不是「有一份日志」，而是**事后能完整复现一次故障**，所以每条记录都要带
上下文：谁（令牌）、何时、从哪来、做了什么、请求体、响应体、耗时、前端上报的
JS 异常与页面状态。

工程约束：
- **绝不阻塞请求**。写盘走内存队列 + 后台协程；队列满就丢弃并计数，请求照常返回。
- **一个令牌一个文件**（按天切分），互不混淆；文件名用令牌的稳定 slug，可读且安全。
- **15 天滚动删除**，启动时与每小时各扫一次。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from core import paths
from core.room import token_slug

MAX_QUEUE = 4096
FLUSH_EVERY = 200
FLUSH_INTERVAL = 1.0
MAX_FIELD = 4000        # 单字段截断，避免一条日志吃掉几 MB
_AUDIT = "_auth"        # 未通过校验的尝试统一进审计文件


def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def _truncate(value: Any, limit: int = MAX_FIELD) -> Any:
    """把任意结构压到可读且不爆量的程度。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"…<+{len(value) - limit}B>"
    if isinstance(value, (list, tuple)):
        out = [_truncate(v, limit // 2) for v in value[:40]]
        if len(value) > 40:
            out.append(f"…<+{len(value) - 40} items>")
        return out
    if isinstance(value, dict):
        out = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= 40:
                out["…"] = f"<+{len(value) - 40} keys>"
                break
            out[str(k)[:64]] = _truncate(v, limit // 2)
        return out
    return _truncate(str(value), limit)


class AccessLog:
    def __init__(self) -> None:
        self.dir: Path = paths.LOG_DIR / "tokens"
        raw = (os.environ.get("CHESS_TOKENS") or "").strip()
        self.enabled = bool(raw)
        # 只认已下发的令牌。来历不明的值一律进审计文件，避免被刷出一堆垃圾文件名
        self.known = {token_slug(t.strip()) for t in raw.split(",") if t.strip()}
        self.retention_days = int(os.environ.get("CHESS_LOG_RETENTION_DAYS") or 15)
        self._q: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue(maxsize=MAX_QUEUE)
        self._buf: List[Dict[str, Any]] = []
        self._task: Optional[asyncio.Task] = None
        self._seq = 0
        self._dropped = 0
        self._written = 0
        self._last_cleanup = 0.0
        if self.enabled:
            self.dir.mkdir(parents=True, exist_ok=True)

    # ── 生命周期 ──
    async def start(self) -> None:
        if not self.enabled or self._task:
            return
        self.cleanup()
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            try:
                item = await asyncio.wait_for(self._q.get(), timeout=FLUSH_INTERVAL)
                self._buf.append(item)
                if len(self._buf) >= FLUSH_EVERY:
                    self._flush()
            except asyncio.TimeoutError:
                self._flush()
            except asyncio.CancelledError:
                self._flush()
                raise
            except Exception as e:      # 日志系统自身绝不能拖垮服务
                print(f"[access_log] writer 异常: {e}")
                self._buf.clear()
            if time.time() - self._last_cleanup > 3600:
                self.cleanup()

    # ── 写入 ──
    def log(self, token: Optional[str], entry: Dict[str, Any]) -> None:
        """非阻塞入队。token 为空或非令牌实例时直接丢弃。"""
        if not self.enabled or not token:
            return
        try:
            slug = token_slug(token) if token != _AUDIT else _AUDIT
            if slug not in self.known:
                slug = _AUDIT
            item = dict(entry)
            item["slug"] = slug
            item["seq"] = self._seq
            self._seq += 1
            self._q.put_nowait(item)
        except asyncio.QueueFull:
            self._dropped += 1
        except Exception:
            pass

    def _flush(self) -> None:
        if not self._buf:
            return
        batch, self._buf = self._buf, []
        grouped: Dict[str, List[str]] = {}
        for it in batch:
            slug = it.pop("slug", "unknown")
            day = _now().strftime("%Y%m%d")
            try:
                line = json.dumps(it, ensure_ascii=False, separators=(",", ":"))
            except Exception:
                # 结构里混进了 bytes 之类，退化成可读文本而不是丢掉整条记录
                line = json.dumps({
                    "t": it.get("t"), "kind": it.get("kind") or "unserializable",
                    "path": it.get("path"), "status": it.get("status"),
                    "raw": _truncate(str(it), 2000),
                }, ensure_ascii=False)
            grouped.setdefault(f"{slug}_{day}.jsonl", []).append(line)
        for name, lines in grouped.items():
            try:
                with open(self.dir / name, "a", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
                self._written += len(lines)
            except Exception as e:
                print(f"[access_log] 写入失败 {name}: {e}")

    # ── 清理 ──
    def cleanup(self) -> Dict[str, int]:
        """删除超过保留期的日志文件。"""
        self._last_cleanup = time.time()
        removed, kept = 0, 0
        if not self.dir.exists():
            return {"removed": 0, "kept": 0}
        cutoff = _now().date() - timedelta(days=self.retention_days)
        for p in self.dir.glob("*.jsonl"):
            day = _file_date(p)
            try:
                if day is None or day < cutoff:
                    p.unlink()
                    removed += 1
                else:
                    kept += 1
            except Exception:
                pass
        return {"removed": removed, "kept": kept}

    # ── 读取（自查/排障） ──
    def files_for(self, token: str) -> List[Path]:
        slug = token_slug(token)
        return sorted(self.dir.glob(f"{slug}_*.jsonl"))

    def tail(self, token: str, limit: int = 200) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for p in self.files_for(token)[-3:]:
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
                for ln in lines:
                    if ln.strip():
                        try:
                            out.append(json.loads(ln))
                        except Exception:
                            pass
            except Exception:
                pass
        return out[-limit:]

    def stats(self) -> Dict[str, Any]:
        files = list(self.dir.glob("*.jsonl")) if self.dir.exists() else []
        size = sum(f.stat().st_size for f in files if f.exists())
        return {
            "enabled": self.enabled,
            "retention_days": self.retention_days,
            "files": len(files),
            "bytes": size,
            "queued": self._q.qsize(),
            "written": self._written,
            "dropped": self._dropped,
        }


def _file_date(p: Path) -> Optional[Any]:
    """从 <slug>_<YYYYMMDD>.jsonl 里解析日期。"""
    try:
        stamp = p.stem.rsplit("_", 1)[-1]
        if len(stamp) == 8 and stamp.isdigit():
            return datetime.strptime(stamp, "%Y%m%d").date()
    except Exception:
        return None
    return None


ACCESS = AccessLog()
