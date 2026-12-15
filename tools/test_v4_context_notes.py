#!/usr/bin/env python3
"""P0-C 上下文笔记机制单测（存储 / 注入 / 后台写 / 生命周期 / 不污染 SSOT）。

跑：python tools/test_v4_context_notes.py
用独立临时 CHESS_RUNTIME_DIR（绝不碰真实 runtime 目录）。

覆盖：
  · 存储：<RUNTIME_DIR>/notes/<game_id>.json，读写/轮次递增/清理
  · 读侧：render_for_user / inject_into 产出「【上一轮留下的笔记】」段，进 user 侧；
          prompts.system_prompt() 静态前缀里不含笔记（DeepSeek 前缀缓存不受影响）
  · 写侧：_write_note_task 用假 LLM 产出 → 去围栏/截断 → 落盘；任何异常静默
  · 调度：schedule_write 在事件循环里起后台任务且强引用不丢
  · 生命周期：/api/restart、/api/reset_configs、AGENT.rollback_last 清笔记；
          悔棋（/api/undo）**不清**笔记（棋局没重置，笔记仍然成立）
  · 隔离：笔记不写进 game.json / build 目录
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

RT = Path(tempfile.mkdtemp(prefix="cn-rt-"))
os.environ["CHESS_RUNTIME_DIR"] = str(RT)          # 必须在 import core.paths 之前

from agent import context_notes as cn              # noqa: E402
from agent import prompts                          # noqa: E402
from agent import llm as llm_mod                   # noqa: E402
from core import paths                             # noqa: E402

PASS = FAIL = 0
FAILS = []


def check(name: str, cond: bool, detail: object = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(f"{name}: {detail}")
        print(f"  FAIL {name}: {detail}")


SAMPLE_NOTE = ("1. 棋种演变：象棋 → 五子棋\n"
               "2. 本轮改动：改 goal.win 为五连，新增 defs.five_in_row\n"
               "3. 当前玩法要点：轮流落子，五连即胜\n"
               "4. 已知缺口/取舍：无\n"
               "5. 可接着改的方向：改成黑白棋")


def t_storage():
    gid = "xiangqi"
    check("storage.in_runtime_dir", str(cn.note_path(gid)).startswith(str(paths.RUNTIME_DIR)),
          str(cn.note_path(gid)))
    check("storage.note_dir_named_notes", cn.note_path(gid).parent.name == "notes",
          str(cn.note_path(gid).parent))
    check("storage.empty_at_start", cn.load_note(gid) == "")
    check("storage.render_empty_when_no_note", cn.render_for_user(gid) == "")

    check("storage.save_ok", cn.save_note(gid, SAMPLE_NOTE) is True)
    check("storage.save_empty_refused", cn.save_note(gid, "   ") is False)
    check("storage.roundtrip", cn.load_note(gid) == SAMPLE_NOTE, cn.load_note(gid))
    raw = json.loads(cn.note_path(gid).read_text(encoding="utf-8"))
    check("storage.record_shape",
          raw.get("game_id") == gid and raw.get("turns") == 1
          and raw.get("note") == SAMPLE_NOTE and "updated_at" in raw, raw)
    cn.save_note(gid, SAMPLE_NOTE)
    raw = json.loads(cn.note_path(gid).read_text(encoding="utf-8"))
    check("storage.turns_increments", raw.get("turns") == 2, raw.get("turns"))

    # 不污染 SSOT / build
    game_json = (ROOT / "games/xiangqi/game.json").read_text(encoding="utf-8")
    check("storage.not_in_game_json", "棋种演变" not in game_json)

    cn.clear_note(gid)
    check("storage.clear_one", cn.load_note(gid) == "")
    cn.save_note("other_game", SAMPLE_NOTE)
    cn.save_note("xiangqi", SAMPLE_NOTE)
    cn.clear_note(None)
    check("storage.clear_all", cn.load_note("other_game") == "" and cn.load_note(gid) == "")


def t_render_and_inject():
    gid = "xiangqi"
    cn.save_note(gid, SAMPLE_NOTE)
    block = cn.render_for_user(gid)
    check("inject.block_has_header", prompts.CONTEXT_NOTE_HEADER in block, block[:80])
    check("inject.block_has_note", "五子棋" in block, block[:120])

    hint = "玩家说：把象棋改成五子棋"
    merged = cn.inject_into(hint, gid)
    check("inject.user_side_keeps_hint", merged.startswith(hint) and block in merged,
          merged[:120])
    check("inject.no_note_passthrough", cn.inject_into(hint, "no_such_game") == hint)

    # 静态前缀不含笔记（笔记必须走 user 侧）
    sys_text = prompts.system_prompt()
    check("inject.system_prompt_static", "五子棋" not in sys_text and "棋种演变" not in sys_text)
    # 截断：超长笔记被压到上限附近
    long_note = "1. 棋种演变：" + "很长的描述" * 400
    cn.save_note(gid, long_note)
    block2 = cn.render_for_user(gid)
    check("inject.long_note_clipped",
          len(block2) <= len(prompts.CONTEXT_NOTE_HEADER) + prompts.CONTEXT_NOTE_MAX_CHARS + 200,
          len(block2))
    cn.clear_note(gid)


def t_writer_task():
    gid = "xiangqi"
    calls = []

    async def fake_chat(messages, **kw):
        calls.append((messages, kw))
        return {"content": "```\n好的，笔记如下：\n" + SAMPLE_NOTE + "\n```"}

    orig = llm_mod.CLIENT.chat
    llm_mod.CLIENT.chat = fake_chat
    logs = []
    try:
        asyncio.run(cn._write_note_task(gid, summary="改成五子棋",
                                        diff_summary='{"goal":1}',
                                        game_meta={"name": "无限制象棋"},
                                        on_log=lambda *a: logs.append(a)))
    finally:
        llm_mod.CLIENT.chat = orig

    note = cn.load_note(gid)
    check("writer.called_llm", len(calls) == 1, len(calls))
    check("writer.messages_have_system_and_user",
          calls and calls[0][0][0]["role"] == "system" and calls[0][0][1]["role"] == "user")
    check("writer.note_saved", note.startswith("1. 棋种演变：象棋 → 五子棋"), note[:80])
    check("writer.fence_stripped", "```" not in note, note[:80])
    check("writer.on_log_called", len(logs) == 1 and logs[0][0] == "context_note", logs)

    # 失败静默：LLM 抛异常不冒泡、旧笔记不被破坏
    async def boom(*a, **k):
        raise RuntimeError("网络挂了")

    orig = llm_mod.CLIENT.chat
    llm_mod.CLIENT.chat = boom
    try:
        asyncio.run(cn._write_note_task(gid, summary="x"))
        silent = True
    except Exception as e:
        silent = False
        err = e
    finally:
        llm_mod.CLIENT.chat = orig
    check("writer.failure_silent", silent, "" if silent else err)
    check("writer.failure_keeps_old_note",
          cn.load_note(gid).startswith("1. 棋种演变：象棋 → 五子棋"))

    # 空回复不落盘
    async def empty(*a, **k):
        return {"content": "   "}

    cn.clear_note(gid)
    orig = llm_mod.CLIENT.chat
    llm_mod.CLIENT.chat = empty
    try:
        asyncio.run(cn._write_note_task(gid, summary="x"))
    finally:
        llm_mod.CLIENT.chat = orig
    check("writer.empty_not_saved", cn.load_note(gid) == "")
    cn.clear_note(gid)


def t_schedule():
    gid = "xiangqi"
    done = asyncio.Event()

    async def fake_chat(messages, **kw):
        await asyncio.sleep(0)
        return {"content": SAMPLE_NOTE}

    async def main_async():
        orig = llm_mod.CLIENT.chat
        llm_mod.CLIENT.chat = fake_chat
        try:
            queued = cn.schedule_write(gid, summary="改成五子棋")
            check("schedule.queued_in_loop", queued is True, queued)
            check("schedule.task_tracked", len(cn._TASKS) >= 1, len(cn._TASKS))
            for _ in range(50):
                if cn.load_note(gid):
                    break
                await asyncio.sleep(0.01)
            check("schedule.note_written_soon",
                  cn.load_note(gid).startswith("1. 棋种演变"), cn.load_note(gid)[:40])
        finally:
            llm_mod.CLIENT.chat = orig

    asyncio.run(main_async())
    check("schedule.tasks_released", len(cn._TASKS) == 0, len(cn._TASKS))
    cn.clear_note(gid)


def t_lifecycle_restart():
    """重置棋局 → 删笔记（/api/restart、/api/reset_configs）。"""
    import main as app_main
    from fastapi.testclient import TestClient

    client = TestClient(app_main.app)          # 不进 lifespan：不起后台线程
    gid = app_main.SESSION.meta().get("id") or "xiangqi"
    cn.save_note(gid, SAMPLE_NOTE)

    r1 = client.post("/api/restart")
    check("lifecycle.restart_ok", r1.status_code == 200, r1.status_code)
    check("lifecycle.restart_clears_note", cn.load_note(gid) == "", cn.load_note(gid)[:40])

    cn.save_note(gid, SAMPLE_NOTE)
    r2 = client.post("/api/reset_configs")
    check("lifecycle.reset_configs_ok", r2.status_code == 200, r2.status_code)
    check("lifecycle.reset_configs_clears_note", cn.load_note(gid) == "",
          cn.load_note(gid)[:40])

    # 悔棋不清笔记：棋局没重置，上一轮笔记仍然描述当前玩法
    cn.save_note(gid, SAMPLE_NOTE)
    r3 = client.post("/api/undo")
    check("lifecycle.undo_ok", r3.status_code == 200, r3.status_code)
    check("lifecycle.undo_keeps_note", cn.load_note(gid) == SAMPLE_NOTE,
          cn.load_note(gid)[:40])
    cn.clear_note(gid)


def t_lifecycle_rollback():
    """撤回修改（agents 回滚）→ 删笔记。"""
    import agent.runtime as rt

    gid = rt.AGENT.game_id
    cn.save_note(gid, SAMPLE_NOTE)
    orig = rt.rollback_last
    rt.rollback_last = lambda: (True, "已回滚到 测试版本")
    try:
        ok, msg = rt.AGENT.rollback_last()
    finally:
        rt.rollback_last = orig
    check("lifecycle.rollback_ok", ok is True, msg)
    check("lifecycle.rollback_clears_note", cn.load_note(gid) == "", cn.load_note(gid)[:40])

    # 回滚失败（没有历史）时笔记留着（当前版本没变）
    cn.save_note(gid, SAMPLE_NOTE)
    rt.rollback_last = lambda: (False, "没有可回滚的版本")
    try:
        ok2, _ = rt.AGENT.rollback_last()
    finally:
        rt.rollback_last = orig
    check("lifecycle.rollback_fail_keeps_note",
          ok2 is False and cn.load_note(gid) == SAMPLE_NOTE, cn.load_note(gid)[:40])
    cn.clear_note(gid)


def main() -> int:
    for fn in (t_storage, t_render_and_inject, t_writer_task, t_schedule,
               t_lifecycle_restart, t_lifecycle_rollback):
        try:
            fn()
        except Exception as e:
            import traceback
            global FAIL
            FAIL += 1
            FAILS.append(f"{fn.__name__} 异常: {type(e).__name__}: {e}")
            print(f"  FAIL {fn.__name__} 异常: {type(e).__name__}: {e}")
            traceback.print_exc()
    print(f"{PASS} passed, {FAIL} failed")
    for f in FAILS[:20]:
        print(" -", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
