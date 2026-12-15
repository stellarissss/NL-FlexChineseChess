"""上下文笔记：上一次改造留下的短笔记（存储 / 生命周期 / 后台生成）。

为什么需要：一轮改造发布后，下一轮 Agent 要「知道上次改成什么、现在是什么」，
但不必读全部历史。于是发布成功后在**后台**让 LLM 写五行短笔记，落盘到
运行时目录；下一轮注入到 **user 侧**（绝不进 system 静态前缀，保住 DeepSeek
前缀缓存），重置棋局 / 撤回修改时删除。

存储（不进 game.json SSOT、不进 build，纯运行时状态）：
  <RUNTIME_DIR>/notes/<game_id>.json = {"game_id", "note", "updated_at", "turns"}

读写的文本格式由 agent/prompts.py 定（context_note_prompt / context_note_writer_messages
/ inject_context_note / CONTEXT_NOTE_MAX_CHARS）；本模块只做存储与生命周期，
拿不到 prompts 接口时静默降级为空（笔记只是增益，不能拖垮改造主流程）。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

from core import paths

# 后台写笔记任务的强引用（asyncio 只持弱引用，丢了会被 GC 取消）
_TASKS: set = set()


def _safe_game_id(game_id: Any) -> str:
    s = str(game_id or "").strip() or "xiangqi"
    return "".join(ch for ch in s if ch.isalnum() or ch in "-_") or "xiangqi"


def notes_dir() -> Path:
    d = paths.RUNTIME_DIR / "notes"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d


def note_path(game_id: Any) -> Path:
    return notes_dir() / f"{_safe_game_id(game_id)}.json"


def _read_raw(game_id: Any) -> Dict[str, Any]:
    try:
        return json.loads(note_path(game_id).read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


# ── 读侧 ────────────────────────────────────────────────────────────
def load_note(game_id: Any) -> str:
    """当前生效的笔记文本（没有/读坏了 → 空串）。"""
    return str(_read_raw(game_id).get("note") or "")


def render_for_user(game_id: Any) -> str:
    """给本轮 user 消息用的上下文段（走 prompts 的渲染与截断；无笔记 → 空串）。"""
    note = load_note(game_id)
    if not note:
        return ""
    try:
        from agent import prompts
        return prompts.context_note_prompt(prev_note=note) or ""
    except Exception:
        try:
            from agent import prompts
            return f"{prompts.CONTEXT_NOTE_HEADER}\n{note[:640]}"
        except Exception:
            return ""


def inject_into(hint: str, game_id: Any) -> str:
    """把笔记段追加到已渲染的 PLANNER_HINT 之后（user 侧）。"""
    block = render_for_user(game_id)
    if not block:
        return hint
    try:
        from agent import prompts
        return prompts.inject_context_note(hint, block)
    except Exception:
        return f"{hint.rstrip()}\n\n{block}"


# ── 写侧 ────────────────────────────────────────────────────────────
def save_note(game_id: Any, text: str) -> bool:
    text = (text or "").strip()
    if not text:
        return False
    path = note_path(game_id)
    data = _read_raw(game_id)
    data.update({"game_id": _safe_game_id(game_id), "note": text,
                 "updated_at": time.time(),
                 "turns": int(data.get("turns") or 0) + 1})
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def clear_note(game_id: Any = None) -> None:
    """删除笔记（重置棋局 / 撤回修改时调用）。game_id=None → 清掉全部笔记。"""
    try:
        if game_id is None:
            for p in notes_dir().glob("*.json"):
                p.unlink(missing_ok=True)
            return
        note_path(game_id).unlink(missing_ok=True)
    except Exception:
        pass


def _clean_note_text(raw: str, limit: int = 0) -> str:
    """去掉模型可能加的标题/代码块围栏，压成以标签开头的短文本。"""
    txt = (raw or "").strip()
    if txt.startswith("```"):
        lines = [ln for ln in txt.splitlines() if not ln.strip().startswith("```")]
        txt = "\n".join(lines).strip()
    # 只保留从「1. 棋种演变」开始的部分（模型偶尔先寒暄一句）
    idx = txt.find("1.")
    if 0 < idx < 80:
        txt = txt[idx:]
    if limit and len(txt) > limit:
        txt = txt[:limit].rstrip() + "…"
    return txt


async def _write_note_task(game_id: Any, summary: str = "", diff_summary: str = "",
                           game_meta: Optional[dict] = None,
                           on_log=None) -> None:
    """后台任务：让 LLM 写一份五行短笔记并落盘。任何失败都静默（不影响玩家）。"""
    try:
        from agent import prompts
        from agent.llm import CLIENT
    except Exception:
        return
    try:
        prev = load_note(game_id)
        if not hasattr(prompts, "context_note_writer_messages"):
            return
        messages = prompts.context_note_writer_messages(
            prev_note=prev, summary=summary, diff_summary=diff_summary,
            game_meta=game_meta)
        resp = await CLIENT.chat(messages, temperature=0.2, max_tokens=700)
        text = (resp or {}).get("content") or ""
        limit = int(getattr(prompts, "CONTEXT_NOTE_MAX_CHARS", 640) or 640)
        text = _clean_note_text(text, limit + 40)
        if not text:
            return
        if save_note(game_id, text) and on_log:
            try:
                on_log("context_note", "已为下一轮留好上下文笔记", text[:80])
            except Exception:
                pass
    except asyncio.CancelledError:
        raise
    except Exception:
        # 笔记只是增益：网络/额度/解析任何异常都不往上冒
        return


def schedule_write(game_id: Any, summary: str = "", diff_summary: str = "",
                   game_meta: Optional[dict] = None, on_log=None) -> bool:
    """发布成功后调用：起一个不阻塞的后台任务写笔记。返回是否已排队。"""
    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_write_note_task(
            game_id, summary=summary, diff_summary=diff_summary,
            game_meta=game_meta, on_log=on_log))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
        return True
    except RuntimeError:
        # 没有事件循环（脚本/测试同步调用）：直接开线程跑，不阻塞调用方
        try:
            import threading
            threading.Thread(target=lambda: asyncio.run(_write_note_task(
                game_id, summary=summary, diff_summary=diff_summary,
                game_meta=game_meta, on_log=on_log)), daemon=True).start()
            return True
        except Exception:
            return False
    except Exception:
        return False
