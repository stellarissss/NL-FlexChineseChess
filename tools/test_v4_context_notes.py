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
from dataclasses import replace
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


def t_noop_finish():
    """无改动 finish：不校验 / 不发布 / 不写笔记 / 不入回滚栈（QA-LIVE-002 探针轮）。

    探针/问答型指令 finish 时不改任何文件：旧实现仍会 push 同内容 build + 写一条
    「本轮改动：无」的笔记，污染回滚栈并稀释笔记信号。现在直接返回「无变化」。
    """
    import agent.runtime as rt
    from agent.workspace import Build, _hash_tree
    from agent.tools import ToolContext

    tmp = Path(tempfile.mkdtemp(prefix="noop-fin-"))
    (tmp / "games/xiangqi").mkdir(parents=True)
    (tmp / "games/xiangqi/game.json").write_text("{}", encoding="utf-8")
    b = Build("noop", tmp)
    b.base_hashes = _hash_tree(tmp)

    calls = {"validate": 0, "publish": 0, "note": 0}
    orig_val = rt.run_validation
    orig_pub = rt.AgentRuntime._publish
    orig_sched = cn.schedule_write

    async def fake_val(*a, **k):
        calls["validate"] += 1
        return {"ok": True, "errors": [], "warnings": [], "stats": {}, "ms": 0}

    async def fake_pub(self, session, summary):
        calls["publish"] += 1

    def fake_sched(*a, **k):
        calls["note"] += 1
        return True

    rt.run_validation = fake_val
    rt.AgentRuntime._publish = fake_pub
    cn.schedule_write = fake_sched
    msg = msg2 = ""
    noop_ok = changed_ok = False
    try:
        ctx = ToolContext(b, "xiangqi")
        ctx.summary = "探针答复：当前玩法仍然是象棋"
        ar = rt.AgentRuntime()
        ar.build = b
        ar.game_id = "xiangqi"
        ar.deadline = time.time() + 100
        msg = asyncio.run(ar._finish(ctx, None))
        noop_ok = (msg.startswith("OK 无变化") and ctx.finished is True
                   and calls == {"validate": 0, "publish": 0, "note": 0}
                   and ar.summary == "探针答复：当前玩法仍然是象棋")

        # 有实际文件改动时才走校验 → 发布 → 写笔记
        b.write("games/xiangqi/game.json", '{"changed": true}')
        ctx2 = ToolContext(b, "xiangqi")
        ctx2.summary = "改了规则"
        ar2 = rt.AgentRuntime()
        ar2.build = b
        ar2.game_id = "xiangqi"
        ar2.deadline = time.time() + 100
        msg2 = asyncio.run(ar2._finish(ctx2, None))
        changed_ok = (msg2.startswith("OK 已发布") and calls["validate"] == 1
                      and calls["publish"] == 1)
    finally:
        rt.run_validation = orig_val
        rt.AgentRuntime._publish = orig_pub
        cn.schedule_write = orig_sched
    check("noop_finish.no_validate_publish_note", noop_ok, (msg, calls))
    check("changed_finish.publishes", changed_ok, (msg2, calls))


def t_budget_exhausted_no_publish():
    """步数/时间耗尽：默认不发布（ENG-P0-015）。

    旧实现会把「已完成部分」校验后自动发布，并以 job=done 结束 + 写笔记；
    QA-LIVE-002 C1 的坏版本就是这么上的线。现在预算耗尽一律 job=error：
    不发布 build、不写笔记、不改 active 指针、不入回滚栈。
    """
    import types
    import agent.runtime as rt
    from agent.workspace import Build, _hash_tree

    tmp = Path(tempfile.mkdtemp(prefix="budget-fin-"))
    (tmp / "games/xiangqi").mkdir(parents=True)
    (tmp / "games/xiangqi/game.json").write_text('{"v": 1}', encoding="utf-8")
    b = Build("budget-test", tmp)
    b.base_hashes = _hash_tree(tmp)
    # 本轮确实改了文件：旧实现会因此进入「校验并发布」分支
    b.write("games/xiangqi/game.json", '{"v": 2}')

    class FakeSession:
        build_dir = tmp
        game_id = "xiangqi"

        @staticmethod
        def meta():
            return {"name": "无限制象棋", "width": 9, "height": 10,
                    "interaction": "move", "games": [{"id": "xiangqi"}]}

    active_path = paths.RUNTIME_DIR / "active.json"
    active_path.write_text(json.dumps({"build": "base-keep", "game": "xiangqi",
                                       "ts": 0, "baseline": "base-keep",
                                       "history": []}), encoding="utf-8")
    active_before = active_path.read_text(encoding="utf-8")
    cn.clear_note("xiangqi")

    orig_create = rt.create_build
    orig_chat = rt.AgentRuntime._chat
    orig_validate = rt.run_validation
    orig_pub = rt.AgentRuntime._publish
    orig_steps = rt.MAX_ORCH_STEPS
    calls = {"validate": 0, "publish": 0}

    async def fake_chat(self, messages, who, first=False):
        return {"content": "", "tool_calls": []}          # 不调工具 → 步数耗尽

    async def fake_validate(*a, **k):
        calls["validate"] += 1
        return {"ok": True, "errors": [], "warnings": [], "stats": {}, "ms": 0}

    async def fake_pub(self, session, summary):
        calls["publish"] += 1

    rt.create_build = lambda base: b
    rt.AgentRuntime._chat = fake_chat
    rt.run_validation = fake_validate
    rt.AgentRuntime._publish = fake_pub
    rt.MAX_ORCH_STEPS = 1
    ar = rt.AgentRuntime()
    # V4.4.6：主循环上界由 budget_policy.max_steps 动态判定，注入 1 步验预算耗尽
    ar.budget_policy = replace(ar.budget_policy, max_steps=1)
    ar.started_at = time.time()
    ar.deadline = time.time() + 100      # 模拟步数耗尽（非时间到）
    try:
        asyncio.run(ar._run("改成五子棋", FakeSession()))
    finally:
        rt.create_build = orig_create
        rt.AgentRuntime._chat = orig_chat
        rt.run_validation = orig_validate
        rt.AgentRuntime._publish = orig_pub
        rt.MAX_ORCH_STEPS = orig_steps

    err = ar.error or ""
    check("budget_exhausted.state_error", ar.state == "error", ar.state)
    check("budget_exhausted.error_says_not_published",
          "未能在预算内完成可交付的改动" in err and "未发布" in err
          and "步数用尽" in err, err)
    check("budget_exhausted.not_published_or_validated",
          calls == {"validate": 0, "publish": 0}, calls)
    check("budget_exhausted.active_unchanged",
          active_path.read_text(encoding="utf-8") == active_before,
          active_path.read_text(encoding="utf-8")[:120])
    check("budget_exhausted.no_note", cn.load_note("xiangqi") == "", cn.load_note("xiangqi")[:60])
    check("budget_exhausted.error_event_emitted",
          any(e.get("kind") == "error" for e in ar.events), ar.events[-1:])

    # 时间预算到点（over_time 分支）：同样不发布，文案区分「时间预算用尽」
    rt.create_build = lambda base: b
    rt.AgentRuntime._chat = fake_chat
    rt.run_validation = fake_validate
    rt.AgentRuntime._publish = fake_pub
    ar2 = rt.AgentRuntime()
    ar2.started_at = time.time() - 400
    ar2.deadline = time.time() - 10          # 已越过 deadline - RESERVE_FOR_DELIVERY
    try:
        asyncio.run(ar2._run("改成五子棋", FakeSession()))
    finally:
        rt.create_build = orig_create
        rt.AgentRuntime._chat = orig_chat
        rt.run_validation = orig_validate
        rt.AgentRuntime._publish = orig_pub
    check("budget_exhausted.time_branch_error",
          ar2.state == "error" and "时间预算用尽" in (ar2.error or "")
          and "未发布" in (ar2.error or "") and calls == {"validate": 0, "publish": 0},
          (ar2.error, calls))
    check("budget_exhausted.time_branch_no_note_and_active_same",
          cn.load_note("xiangqi") == ""
          and active_path.read_text(encoding="utf-8") == active_before,
          cn.load_note("xiangqi")[:40])


def t_budget_and_tool_log():
    """步数预算 300 + 时间护盾不变；任务记录留住工具序列/最后一次工具错误（ENG-P0-017/022）。"""
    import agent.runtime as rt
    check("budget.max_orch_steps_300", rt.MAX_ORCH_STEPS == 300, rt.MAX_ORCH_STEPS)
    check("budget.time_guard_unchanged",
          rt.HARD_BUDGET == 360.0 and rt.RESERVE_FOR_DELIVERY > 0,
          (rt.HARD_BUDGET, rt.RESERVE_FOR_DELIVERY))

    ar = rt.AgentRuntime()
    ar.job_id = "1700000000000"
    ar.state = "done"
    ar._note_tool("read_file", {"path": "games/xiangqi/game.json"}, "ok 320 行")
    ar._note_tool("write_file", {"path": "games/xiangqi/game.json"}, "ERROR: E_REF_UNRESOLVED")
    ar._note_tool("validate", {}, "ok")
    check("toollog.sequence",
          [t["n"] for t in ar.tool_log] == ["read_file", "write_file", "validate"]
          and [t["ok"] for t in ar.tool_log] == [True, False, True],
          ar.tool_log)
    check("toollog.last_error",
          "write_file" in ar.last_tool_error and "E_REF_UNRESOLVED" in ar.last_tool_error,
          ar.last_tool_error)
    ar.persist()
    d = rt.AgentRuntime.restore("1700000000000") or {}
    check("toollog.persisted",
          isinstance(d.get("tools"), list) and len(d.get("tools")) == 3
          and d["tools"][1].get("ok") is False
          and "E_REF_UNRESOLVED" in str(d.get("last_tool_error") or ""),
          {k: str(d.get(k))[:120] for k in ("tools", "last_tool_error")})

    # 滚动留痕（ENG-P0-022 / ENG-P0-032 V4.1.1）：连续 8 个 job 各 persist 一次 →
    # recent_jobs 保留最近 RECENT_JOBS_KEEP=8 个（最新在前），每项都带
    # tools/last_tool_error/state/summary/ts；更早的才会被挤出去。
    ar.job_id = "1700000000000"
    ar.persist()  # 先让当前 job 进入 recent_jobs
    for i in range(1, 8):
        ar.job_id = f"17000000000{i}"
        ar.state = "running" if i < 7 else "done"
        ar.summary = f"job-{i} 摘要"
        ar.tool_log = []
        ar._note_tool("read_file", {"path": f"f{i}.json"}, "ok")
        ar._note_tool("validate", {}, f"ERROR: E{i}")
        ar.last_tool_error = f"validate: ERROR: E{i}"
        ar.persist()
    d2 = rt.AgentRuntime.restore("170000000007") or {}
    rj = d2.get("recent_jobs") or []
    want_ids = [f"17000000000{i}" for i in (7, 6, 5, 4, 3, 2, 1)] + ["1700000000000"]
    check("toollog.recent_jobs_roll",
          isinstance(rj, list) and len(rj) == rt.RECENT_JOBS_KEEP == 8
          and [x.get("job_id") for x in rj] == want_ids
          and all({"tools", "last_tool_error", "state", "summary", "ts"} <= set(x)
                  for x in rj)
          and len(rj[0].get("tools") or []) == 2
          and "E7" in str(rj[0].get("last_tool_error"))
          and rj[0].get("summary") == "job-7 摘要",
          [(x.get("job_id"), len(x.get("tools") or [])) for x in rj])
    # 再滚 1 个 job（共 9 个）→ 最早的 1700000000000 被挤出，仍只留 8 个
    ar.job_id = "170000000008"
    ar.state = "done"
    ar.summary = "job-8 摘要"
    ar.tool_log = []
    ar.persist()
    d2b = rt.AgentRuntime.restore("170000000008") or {}
    rjb = d2b.get("recent_jobs") or []
    check("toollog.recent_jobs_roll_evicts_oldest",
          len(rjb) == rt.RECENT_JOBS_KEEP == 8
          and [x.get("job_id") for x in rjb]
          == [f"17000000000{i}" for i in (8, 7, 6, 5, 4, 3, 2, 1)]
          and "1700000000000" not in [x.get("job_id") for x in rjb],
          [x.get("job_id") for x in rjb])
    check("toollog.recent_jobs_top_compat",
          d2.get("job_id") == "170000000007"
          and len(d2.get("tools") or []) == 2
          and "E7" in str(d2.get("last_tool_error") or ""),
          (d2.get("job_id"), len(d2.get("tools") or [])))

    # ENG-P0-026（P2 可观测性）：validations 摘要落盘（最多 8 条，每条 ≤3 error / ≤2 warning，
    # 单条截断），且旧字段（tools/last_tool_error/validation）保持兼容。
    ar3 = rt.AgentRuntime()
    ar3.job_id = "1700000000099"
    ar3.state = "done"
    long_err = "落子类棋子 'disc' 同时声明了 place 与 moves：" + "x" * 800
    ar3._note_validation("validate", False,
                         [long_err, "e2", "e3", "e4"], ["w1", "w2", "w3"])
    ar3._note_validation("compile_rules", True, [], [])
    for i in range(10):
        ar3._note_validation("validate", False, [f"err-{i}"], [])
    ar3.persist()
    d3 = rt.AgentRuntime.restore("1700000000099") or {}
    vals = d3.get("validations") or []
    rj3 = (d3.get("recent_jobs") or [{}])[0].get("validations") or []
    check("validations.persisted_and_capped",
          isinstance(vals, list) and len(vals) == ar3.VALIDATIONS_KEEP == 8
          and [v.get("tool") for v in vals] == ["validate"] * 8
          and vals[-1].get("errors") == ["err-9"],
          vals[:2])
    check("validations.recent_jobs_has_field",
          isinstance(rj3, list) and len(rj3) == 8, rj3[:1])
    # 截断口径：≤3 条 error / ≤2 条 warning，单条 ≤300 字
    ar4 = rt.AgentRuntime()
    ar4.job_id = "1700000000098"
    ar4._note_validation("validate", False, [long_err, "e2", "e3", "e4"], ["w1", "w2", "w3"])
    v0 = ar4.validations[0]
    check("validations.truncation",
          len(v0["errors"]) == 3 and len(v0["warnings"]) == 2
          and all(len(e) <= ar4.VALIDATION_TEXT_MAX + 1 for e in v0["errors"])
          and "同时声明了 place 与 moves" in v0["errors"][0]
          and isinstance(v0.get("ts"), (int, float)),
          v0)
    # 旧字段兼容：字段集仍包含既有键
    check("validations.backward_compat_fields",
          {"job_id", "state", "summary", "tools", "last_tool_error",
           "validation", "validations"} <= set(d3),
          sorted(d3))


def t_eval_rule_tool_path():
    """eval_rule 在 runtime 工具分发链路里的最小路径（只读、不写文件、进工具留痕）。"""
    import asyncio
    import agent.runtime as rt
    import agent.tools as tools_mod
    from agent.workspace import Build
    from agent.tools import ToolContext

    check("eval_rule.in_read_only_tools", "eval_rule" in rt.READ_ONLY_TOOLS)

    tmp = Path(tempfile.mkdtemp(prefix="eval-rule-"))
    gdir = tmp / "games/xiangqi"
    gdir.mkdir(parents=True)
    (gdir / "game.json").write_text(
        (ROOT / "games/xiangqi/game.json").read_text(encoding="utf-8"), encoding="utf-8")
    b = Build("eval-rule-test", tmp)
    ctx = ToolContext(b, "xiangqi")
    before = (gdir / "game.json").read_text(encoding="utf-8")

    async def _run():
        r1 = await tools_mod.dispatch(ctx, "eval_rule", {
            "expr": {"len": {"var": "pieces"}}})
        r2 = await tools_mod.dispatch(ctx, "eval_rule", {
            "expr": {"var": "missing_name_xyz"}})
        return r1, r2

    r1, r2 = asyncio.run(_run())
    try:
        j1 = json.loads(r1)
    except Exception:
        j1 = {"raw": r1}
    check("eval_rule.tool_dispatch_ok",
          j1.get("ok") is True and j1.get("value") == 32,
          j1)
    check("eval_rule.tool_dispatch_error_shape",
          r2.startswith("{") and json.loads(r2).get("ok") is False
          and "E_REF_UNRESOLVED" in str(json.loads(r2).get("error")),
          r2[:200])
    check("eval_rule.tool_read_only",
          ctx.writes == 0 and ctx.rules_modified is False
          and ctx.game_json_modified is False
          and (gdir / "game.json").read_text(encoding="utf-8") == before,
          (ctx.writes, ctx.rules_modified))
    # 工具调用留痕：_note_tool 把 eval_rule 记入 tool_log（ok=True）
    ar = rt.AgentRuntime()
    ar._note_tool("eval_rule", {"expr": {"len": {"var": "pieces"}}}, r1)
    check("eval_rule.tool_logged",
          ar.tool_log and ar.tool_log[-1]["n"] == "eval_rule"
          and ar.tool_log[-1]["ok"] is True, ar.tool_log[-1:])


def t_eval_rule_guardrail():
    """eval_rule 收敛护栏（ENG-P0-028 / QA-LIVE-008 B1）：软阈值 notice / 硬阈值软禁用 /
    单 job 总配额 / 重复检测 / 非 eval 调用清零 / B7 留痕 a 非空。
    且护栏只作用于 eval_rule —— validate / finish / 编辑类工具永远可用（不死锁）。"""
    import agent.runtime as rt
    from agent.runtime import EvalRuleGovernor

    # V4.4.3 P0：阈值放宽到与主闸同量级（soft50/hard200/quota200/dup20），
    # 仍是纯状态机、只作用于 eval_rule，消除「正常改造被误判循环」。
    check("guard.constants_sane",
          rt.EVAL_RULE_SOFT_STREAK == 50 and rt.EVAL_RULE_HARD_STREAK == 200
          and rt.EVAL_RULE_TOTAL_QUOTA == 240 and rt.EVAL_RULE_DUP_STREAK == 20
          and rt.EVAL_RULE_SOFT_STREAK < rt.EVAL_RULE_HARD_STREAK <= rt.EVAL_RULE_TOTAL_QUOTA,
          (rt.EVAL_RULE_SOFT_STREAK, rt.EVAL_RULE_HARD_STREAK, rt.EVAL_RULE_TOTAL_QUOTA))

    OK_RESULT = json.dumps({"ok": True, "scope": "opening", "side": "red", "value": 32})

    # 1) 连续软阈值：前 SOFT-1 次无 notice，第 SOFT 次起返回体带 notice（仍是 ok=true 原结果）
    g = EvalRuleGovernor()
    last = ""
    for i in range(rt.EVAL_RULE_SOFT_STREAK - 1):
        a = {"expr": {"var": f"x{i}"}}          # 不同 expr，避免触发重复拦截
        assert g.before(a) is None
        last = g.after(a, OK_RESULT)
    p9 = json.loads(last)
    check("guard.soft_no_notice_before_threshold", "notice" not in p9, p9)
    a_soft = {"expr": {"var": f"x{rt.EVAL_RULE_SOFT_STREAK - 1}"}}
    blocked = g.before(a_soft)
    last_soft = g.after(a_soft, OK_RESULT)
    psoft = json.loads(last_soft)
    check("guard.soft_notice_appended",
          blocked is None and psoft.get("ok") is True and psoft.get("value") == 32
          and "notice" in psoft
          and f"已连续自测 {rt.EVAL_RULE_SOFT_STREAK} 次" in psoft["notice"]
          and "validate" in psoft["notice"] and "finish" in psoft["notice"]
          and "不要逐格穷举" in psoft["notice"], psoft)
    check("guard.soft_notice_recorded",
          g.streak == rt.EVAL_RULE_SOFT_STREAK and g.total == rt.EVAL_RULE_SOFT_STREAK
          and "立即 validate() → finish()" in g.last_notice,
          (g.streak, g.total, g.last_notice[:60]))

    # 2) 非 eval_rule 工具调用（编辑/patch/compile/validate）→ 连续计数清零（解除软阈值）
    g.observe_other("patch_rules", writes=1)
    check("guard.other_tool_resets_streak",
          g.streak == 0 and g.dup_streak == 0
          and g.total == rt.EVAL_RULE_SOFT_STREAK and g.last_key == "",
          (g.streak, g.total))
    a_after = {"expr": {"var": "x10"}}
    check("guard.other_tool_allows_eval", g.before(a_after) is None, "still blocked")
    no_notice = g.after(a_after, OK_RESULT)
    check("guard.no_notice_after_reset", "notice" not in json.loads(no_notice), no_notice)

    # 3) 连续硬阈值：HARD 连发 → 第 HARD+1 次起软禁用（ok=false、配额文案、不再求值）
    g2 = EvalRuleGovernor()
    for i in range(rt.EVAL_RULE_HARD_STREAK):
        assert g2.before({"expr": {"var": f"y{i}"}}) is None
        g2.after({"expr": {"var": f"y{i}"}}, OK_RESULT)
    H = rt.EVAL_RULE_HARD_STREAK
    check("guard.hard_threshold_reached",
          g2.streak == H and g2.total == H and g2.quota_exhausted(),
          (g2.streak, g2.total))
    b_hard = g2.before({"expr": {"var": f"y{H}"}})
    jb = json.loads(b_hard) if b_hard else {}
    check("guard.hard_block_response",
          jb.get("ok") is False and jb.get("blocked") is True
          and "自测配额已用尽" in str(jb.get("error"))
          and "validate() 并 finish()" in str(jb.get("error")), jb)
    check("guard.hard_block_not_counted",
          g2.total == H and g2.blocked_calls == 1, (g2.total, g2.blocked_calls))
    # 非 eval 推进动作解除连续型软禁用（单个连续计数清零，总配额不重置）
    g2.observe_other("write_file", writes=2)
    check("guard.hard_block_lifted_by_edit",
          g2.before({"expr": {"var": f"y{H+1}"}}) is None
          and g2.total == H + 1 and g2.streak == 1,
          (g2.total, g2.streak))
    g2.after({"expr": {"var": f"y{H+1}"}}, OK_RESULT)

    # 4) 单 job 总配额 QUOTA：即使中间穿插编辑（连续计数清零），总量到顶也不再放行
    Q = rt.EVAL_RULE_TOTAL_QUOTA
    g3 = EvalRuleGovernor()
    batch = 10
    n_rounds = Q // batch
    for round_ in range(n_rounds):
        for i in range(batch):
            assert g3.before({"expr": {"var": f"z{round_}-{i}"}}) is None
            g3.after({"expr": {"var": f"z{round_}-{i}"}}, OK_RESULT)
        if round_ < n_rounds - 1:
            g3.observe_other("patch_rules", writes=round_ + 1)
    check("guard.total_quota_reached",
          g3.total == Q and g3.streak == batch, (g3.total, g3.streak))
    bq = g3.before({"expr": {"var": "z-final"}})
    jq = json.loads(bq) if bq else {}
    check("guard.total_quota_blocks",
          jq.get("ok") is False and "自测配额已用尽" in str(jq.get("error")), jq)
    g3.observe_other("patch_rules", writes=99)
    bq2 = g3.before({"expr": {"var": "z-final2"}})
    check("guard.total_quota_not_reset_by_edit",
          bq2 is not None and json.loads(bq2).get("ok") is False and g3.total == Q,
          (g3.total, str(bq2)[:80]))

    # 5) 重复检测：同一 (expr+bindings+scope) 第 DUP 次起直接返回 duplicate（不再求值）
    D = rt.EVAL_RULE_DUP_STREAK
    g4 = EvalRuleGovernor()
    same = {"expr": {"len": {"var": "pieces"}}, "bindings": {"s": "red"}, "scope": "opening"}
    last_dup = ""
    for _ in range(D - 1):
        g4.before(same)
        last_dup = g4.after(same, OK_RESULT)
    check("guard.dup_before_threshold_normal",
          "duplicate" not in json.loads(last_dup) and g4.dup_streak == D - 1,
          g4.dup_streak)
    dup = g4.before(same)
    jd = json.loads(dup) if dup else {}
    check("guard.duplicate_at_threshold_short_circuit",
          jd.get("ok") is True and jd.get("duplicate") is True
          and "同一表达式已求值多次" in str(jd.get("notice"))
          and jd.get("value") == 32 and g4.duplicate_calls == 1, jd)
    other = dict(same)
    other["scope"] = "live"
    check("guard.dup_key_includes_scope_bindings", g4.before(other) is None,
          "wrongly treated as duplicate")

    # 6) 运行时链路：护栏只拦 eval_rule；validate/finish/编辑永不被禁；被拦时不再实际求值
    dispatched = []

    async def fake_dispatch(ctx, name, args):
        dispatched.append(name)
        if name == "eval_rule":
            return OK_RESULT
        return "ok"

    ar = rt.AgentRuntime()
    orig_disp = rt.dispatch
    rt.dispatch = fake_dispatch
    try:
        async def _pump():
            for i in range(rt.EVAL_RULE_HARD_STREAK):
                await ar._guarded_dispatch(None, "eval_rule", {"expr": {"var": f"q{i}"}})
            blocked = await ar._guarded_dispatch(None, "eval_rule",
                                                 {"expr": {"var": "q-final"}})
            v = await ar._guarded_dispatch(None, "validate", {})
            f_ = await ar._guarded_dispatch(None, "finish", {})
            e = await ar._guarded_dispatch(None, "patch_rules", {"path": "defs.x"})
            unblocked = await ar._guarded_dispatch(None, "eval_rule",
                                                   {"expr": {"var": "q-after"}})
            return blocked, v, f_, e, unblocked

        blocked, v, f_, e, unblocked = asyncio.run(_pump())
    finally:
        rt.dispatch = orig_disp
    n_eval = dispatched.count("eval_rule")
    check("guard.runtime_blocks_eval_only",
          json.loads(blocked).get("ok") is False and "自测配额已用尽" in blocked
          and v == "ok" and f_ == "ok" and e == "ok"
          and n_eval == rt.EVAL_RULE_HARD_STREAK + 1,
          (blocked[:80], v, f_, e, n_eval))
    check("guard.runtime_unblocked_after_edit",
          json.loads(unblocked).get("ok") is True
          and "duplicate" not in json.loads(unblocked), unblocked[:120])

    # 7) B7 留痕：tool_log.a 带 expr 与结果摘要（截断），失败/被拦 ok=false
    ar2 = rt.AgentRuntime()
    ar2._note_tool("eval_rule", {"expr": {"len": {"var": "pieces"}}},
                   json.dumps({"ok": True, "scope": "opening", "side": "red", "value": 32}))
    t_ok = ar2.tool_log[-1]
    check("guard.b7_note_has_expr_and_value",
          t_ok["n"] == "eval_rule" and t_ok["ok"] is True
          and "pieces" in t_ok["a"] and "ok=true" in t_ok["a"] and "value=32" in t_ok["a"],
          t_ok)
    long_expr = {"nested": {"and": [{"var": f"very_long_name_{i}"} for i in range(30)]}}
    long_bind = {"s": "red", "k": "x" * 200}
    ar2._note_tool("eval_rule", {"expr": long_expr, "bindings": long_bind}, OK_RESULT)
    t_long = ar2.tool_log[-1]["a"]
    check("guard.b7_note_truncated",
          len(t_long) <= (rt.AgentRuntime.EVAL_RULE_ARG_MAX
                          + rt.AgentRuntime.EVAL_RULE_RESULT_MAX + 8)
          and "… → " in t_long and "ok=true value=32" in t_long,
          (len(t_long), t_long[:80]))
    ar2._note_tool("eval_rule", {"expr": {"len": {"var": "pieces"}}},
                   json.dumps({"ok": False,
                               "error": "eval_rule 自测配额已用尽（连续自测未推进规则）。" * 4}))
    t_err = ar2.tool_log[-1]
    check("guard.b7_note_error_and_ok_false",
          t_err["ok"] is False and "ok=false" in t_err["a"]
          and "自测配额已用尽" in t_err["a"] and len(t_err["a"]) <= 288, t_err)


def t_gc_protects_baseline():
    """gc 必须保护 active / baseline / history 引用的 build（ENG-P0-028 / QA-LIVE-008 B3）。"""
    import agent.workspace as ws

    tmp = Path(tempfile.mkdtemp(prefix="gc-protect-"))
    builds = tmp / "builds"
    builds.mkdir(parents=True)
    rel_base = "rel-20261216-035356-448"
    rel_old = "rel-20261216-010000-000"
    names = [rel_base, rel_old] + [f"b{i:02d}" for i in range(14)]
    t0 = time.time() - 10000
    for i, n in enumerate(names):
        d = builds / n
        d.mkdir()
        (d / "manifest.json").write_text(json.dumps({"id": n}), encoding="utf-8")
        os.utime(d, (t0 + i * 10, t0 + i * 10))      # mtime 递增：rel_* 最旧，b13 最新
    active_json = {
        "build": "b13", "game": "xiangqi",
        "baseline": rel_base,
        "history": [
            {"build": rel_base, "baseline": rel_base},
            {"build": rel_old, "baseline": rel_base},
            {"build": "b12", "baseline": rel_base},
        ],
        "version": "2.0.0-beta",
    }
    orig_bd = ws.paths.BUILDS_DIR
    orig_read = ws.paths.read_active
    orig_write = ws.paths.write_active
    ws.paths.BUILDS_DIR = builds
    ws.paths.read_active = lambda: dict(active_json)
    try:
        ws.gc(keep=6)
        remaining = sorted(d.name for d in builds.iterdir() if d.is_dir())
        check("gc.keeps_baseline_and_history",
              {rel_base, rel_old, "b12", "b13"} <= set(remaining), remaining)
        check("gc.trims_others_to_keep",
              len(remaining) == 6 and "b00" not in remaining and "b01" not in remaining
              and "b11" in remaining and "b10" in remaining, remaining)
        check("gc.keeps_newest_non_protected",
              set(remaining) == {rel_base, rel_old, "b12", "b13", "b11", "b10"}, remaining)
        # gc 后 rollback_last 仍能踩到 history 里的层（目标目录存在、baseline 校验通过）
        written = {}

        def _write(d):
            written.update(d)

        ws.paths.write_active = _write
        ok, msg = ws.rollback_last()
        check("gc.rollback_still_works_after_gc",
              ok is True and str(written.get("build")) == "b12"
              and written.get("baseline") == rel_base, (ok, msg, written))
    finally:
        ws.paths.BUILDS_DIR = orig_bd
        ws.paths.read_active = orig_read
        ws.paths.write_active = orig_write


def t_loop_guard():
    """V4.3.0 反循环精确闸（契约 §4.4）：唯一硬闸 = 同 key 连续 200 次。

    覆盖：新常量口径（旧软/硬/stale/no-tool/短阈值全部停用为 0）/ 只读 52 次不截停 /
    同 key 第 4 次起缓存+notice 不 abort / 同 key 199 不 abort、200 abort /
    不同参数·写工具·推进即清零 / 写类工具永不被拦 / no-op 方法惰性 /
    缓存有界 FIFO / snapshot 新字段 / EvalRuleGovernor 旧语义不变 /
    运行时链路与 worker 独立 guard。
    """
    import agent.runtime as rt
    from agent.runtime import EvalRuleGovernor, LoopGuard

    # 0) 常量口径：新精确闸常量 + 旧截停常量停用为 0 + 已删符号不存在
    check("loop.constants_sane",
          rt.LOOP_DUP_LIMIT_HIGH == 200 and rt.LOOP_DUP_NOTICE_FROM == 4
          and rt.LOOP_DUP_LIMIT == 4
          and rt.LOOP_READONLY_SOFT == 0 and rt.LOOP_READONLY_HARD == 0
          and rt.LOOP_NO_TOOL_LIMIT == 0 and rt.LOOP_FAIL_REPEAT == 0
          and rt.LOOP_STALE_SOFT == 0 and rt.LOOP_STALE_ABORT == 0
          and rt.LOOP_ABORT_AFTER_BLOCKS == 0
          and not hasattr(rt, "LOOP_HARD_USER_MSG")
          and not hasattr(rt, "LOOP_SOFT_USER_MSG"),
          (rt.LOOP_DUP_LIMIT_HIGH, rt.LOOP_DUP_NOTICE_FROM, rt.LOOP_DUP_LIMIT))

    OK = json.dumps({"ok": True, "content": "file body", "lines": 320})

    # 1) V4.3.0：52 次只读（不同参数）不再被软/硬闸截停，全部放行、不 abort
    g = LoopGuard()
    blocked_any = False
    for i in range(52):
        a = {"path": f"games/xiangqi/f{i}.json"}
        if g.before("read_file", a) is not None:
            blocked_any = True
        g.after("read_file", a, OK)
    check("loop.readonly_52_not_blocked",
          blocked_any is False and g.aborted is False
          and g.hard_active() is False and g.soft_notices == 0
          and g.hard_blocked == 0 and g.readonly_total == 52
          and g.dup_streak_max == 1,
          (blocked_any, g.readonly_total, g.dup_streak_max))
    # 保留的 no-op 方法：恒惰性，不中止、不产提示
    check("loop.noop_methods_inert",
          g.take_stale_notice() == "" and g.note_no_tool(False) is False
          and g.note_step(all_readonly=True) == 0 and g.aborted is False,
          (g.take_stale_notice(), g.aborted))

    # 2) 同 key 第 1-3 次放行；第 4 次起缓存 + notice（不 abort、不阻断）
    g3 = LoopGuard()
    args = {"path": "games/xiangqi/game.json", "start": 1, "end": 40}
    r1 = json.dumps({"ok": True, "value": 42})
    before_vals = []
    for _ in range(4):
        before_vals.append(g3.before("read_file", args))
        g3.after("read_file", args, r1)
    check("loop.dup_first_three_pass",
          all(v is None for v in before_vals[:3]), before_vals[:3])
    j4 = json.loads(before_vals[3]) if before_vals[3] else {}
    check("loop.dup_fourth_cached_not_abort",
          j4.get("duplicate") is True and j4.get("loop_guard") is True
          and j4.get("value") == 42 and j4.get("ok") is True
          and g3.dup_blocked == 1 and g3.aborted is False
          and "换参数" in str(j4.get("notice")),
          (j4, g3.dup_blocked, g3.aborted))
    # 参数顺序无关（键序不同 = 同一调用，第 4 次起命中缓存短路）
    g3b = LoopGuard()
    for a in ({"path": "a.json", "start": 1}, {"start": 1, "path": "a.json"},
              {"path": "a.json", "start": 1}):
        g3b.before("read_file", a)
        g3b.after("read_file", a, r1)
    check("loop.dup_key_is_key_order_free",
          g3b.before("read_file", {"start": 1, "path": "a.json"}) is not None
          and g3b.dup_blocked == 1, g3b.dup_blocked)
    # 不同参数 / 不同工具不误判
    check("loop.dup_different_args_ok",
          g3.before("read_file", {"path": "games/xiangqi/other.json"}) is None)
    check("loop.dup_different_tool_ok",
          g3.before("grep", dict(args)) is None)
    # 推进动作清零计数（V4.4.6：不同参数/换工具只读 = 实质进展，清零无进展连击并递增 epoch）
    g3.on_progress("patch_rules")
    epoch_before = g3.epoch
    check("loop.dup_reset_by_progress",
          g3.before("read_file", args) is None
          and g3.no_progress_streak == 1
          and g3.epoch == epoch_before + 1 and g3.epoch > 1,
          (g3.no_progress_streak, g3.epoch, epoch_before))

    # 3) 唯一硬闸：同 key 199 次不 abort、第 200 次 abort
    gh = LoopGuard()
    for _ in range(199):
        gh.before("read_file", {"path": "same.json"})
    check("loop.dup_199_not_aborted",
          gh.aborted is False and gh.should_abort() is False
          and gh.dup_streak_max == 199 and gh.dup_blocked == 196,
          (gh.aborted, gh.dup_streak_max, gh.dup_blocked))
    j200 = gh.before("read_file", {"path": "same.json"})
    jb = json.loads(j200) if j200 else {}
    check("loop.dup_200_aborts",
          gh.aborted is True and gh.should_abort() is True and gh.abort_check() is True
          and jb.get("blocked") is True and jb.get("loop_guard") is True
          and "判定为卡死循环" in str(jb.get("error"))
          and "本轮改动未发布" in str(jb.get("error")),
          (gh.aborted, jb))

    # 4) 写类 / 检查类工具永不被拦（自由度契约，不死锁）
    prog_tools = ("write_file", "edit_file", "delete_file", "patch_rules",
                  "patch_config", "register_plugin", "compile_rules",
                  "validate", "finish", "spawn_workers", "report")
    gw = LoopGuard()
    check("loop.progress_tools_never_blocked",
          all(gw.before(n, {"path": "p"}) is None for n in prog_tools)
          and gw.aborted is False, prog_tools)

    # eval_rule：V4.3.0 走统一只读精确闸（第 4 次起缓存短路，无单独软禁令）
    g4 = LoopGuard()
    same = {"expr": {"len": {"var": "pieces"}}}
    ev = [g4.before("eval_rule", same) for _ in range(5)]
    check("loop.eval_rule_dup_counted",
          all(v is None for v in ev[:3]) and ev[3] is not None
          and g4.dup_blocked >= 1 and g4.aborted is False,
          (ev[3], g4.dup_blocked, g4.aborted))

    # 5) 缓存与计数有界（不无限占内存）
    g5 = LoopGuard()
    for i in range(150):
        a = {"path": f"c{i}"}
        g5.before("read_file", a)
        g5.after("read_file", a, "x" * 100)
    check("loop.cache_bounded",
          len(g5._cache) <= rt.LOOP_CACHE_MAX_ENTRIES == 100
          and g5._cache_bytes <= rt.LOOP_CACHE_MAX_TOTAL,
          (len(g5._cache), g5._cache_bytes))
    check("loop.cache_fifo_evicts_oldest",
          ("read_file|" + json.dumps({"path": "c0"}, sort_keys=True)) not in g5._cache
          and len(g5._cache) == 100, len(g5._cache))
    g5b = LoopGuard()
    g5b.before("read_file", {"path": "big"})
    g5b.after("read_file", {"path": "big"}, "y" * (rt.LOOP_CACHE_MAX_BYTES + 1))
    check("loop.oversize_result_not_cached", len(g5b._cache) == 0, len(g5b._cache))

    # 6) note_no_tool / note_step：保留为 no-op，恒不中止（no-tool=3 / 步级只读已删）
    g8 = LoopGuard()
    no_tool_rets = [g8.note_no_tool(False) for _ in range(8)]
    check("loop.no_tool_never_aborts",
          all(r is False for r in no_tool_rets)
          and g8.aborted is False and g8.no_tool_streak == 8,
          (no_tool_rets, g8.aborted, g8.no_tool_streak))
    g9 = LoopGuard()
    check("loop.no_tool_validation_ok_no_streak",
          g9.note_no_tool(True) is False and g9.no_tool_streak == 0
          and g9.aborted is False, (g9.no_tool_streak, g9.aborted))
    g9.note_no_tool(False)
    check("loop.note_step_is_noop",
          g9.note_step(all_readonly=True, progressed=False) == 0
          and g9.no_tool_streak == 1 and g9.aborted is False,
          (g9.no_tool_streak, g9.aborted))

    # 7) snapshot：旧可观测字段全保留 + V4.3.0 三技能字段与精确闸字段
    need = {"readonly_streak", "readonly_max_streak", "readonly_total",
            "dup_blocked", "hard_blocked", "soft_notices", "blocked_steps",
            "aborted", "abort_reason", "no_tool_streak",
            "skills_index_lines", "skills_total", "evolve_last_op",
            "loop_dup_limit_high", "dup_streak_max"}
    snap0 = LoopGuard().snapshot()
    check("loop.snapshot_fields", need <= set(snap0), sorted(snap0))
    check("loop.snapshot_new_field_values",
          snap0.get("loop_dup_limit_high") == 200
          and isinstance(snap0.get("dup_streak_max"), int)
          and isinstance(snap0.get("skills_index_lines"), int)
          and isinstance(snap0.get("skills_total"), int)
          and isinstance(snap0.get("evolve_last_op"), str),
          snap0)

    # 8) EvalRuleGovernor.observe_other 旧语义不变：只读穿插不清零，写进展清零
    eg = EvalRuleGovernor()
    for i in range(3):
        eg.before({"expr": {"var": f"v{i}"}})
        eg.after({"expr": {"var": f"v{i}"}}, OK)
    eg.observe_other("read_file", writes=3)
    eg.observe_other("grep", writes=0)
    eg.observe_other("get_state", writes=None)
    check("loop.observe_other_readonly_keeps_eval_streak",
          eg.streak == 3 and eg.total == 3, (eg.streak, eg.total))
    eg.observe_other("patch_rules", writes=4)
    check("loop.observe_other_progress_resets_eval_streak",
          eg.streak == 0 and eg.total == 3, (eg.streak, eg.total))

    # 9) 运行时链路：_run_tool → _guarded_dispatch（注入低阈 guard 验同一条代码路径；
    #    200 的边界值本身已在上面 dup_199/dup_200 验证）。写工具在 abort 后仍不拦。
    ar = rt.AgentRuntime()
    ar._loop_guard = LoopGuard(dup_limit_high=5)
    dispatched = []

    async def fake_dispatch(ctx, name, args):
        dispatched.append(name)
        return "ok"

    orig_disp = rt.dispatch
    rt.dispatch = fake_dispatch
    try:
        async def _pump():
            for i in range(4):
                await ar._run_tool(None, {"id": f"c{i}", "name": "read_file",
                                          "args": {"path": "same.json"}})
            aborted_before = ar._loop_guard.aborted
            blocked = await ar._run_tool(None, {"id": "cX", "name": "read_file",
                                                "args": {"path": "same.json"}})
            wrote = await ar._run_tool(None, {"id": "cW", "name": "write_file",
                                              "args": {"path": "pW.json"}})
            return aborted_before, blocked, wrote

        aborted_before, blocked, wrote = asyncio.run(_pump())
    finally:
        rt.dispatch = orig_disp
    jbk = json.loads(blocked) if blocked else {}
    check("loop.runtime_exact_gate_aborts",
          aborted_before is False and jbk.get("blocked") is True
          and jbk.get("loop_guard") is True
          and "判定为卡死循环" in str(jbk.get("error"))
          and dispatched.count("read_file") == 3  # 前 3 次真 dispatch，第 4 次起缓存短路
          and wrote == "ok",
          (aborted_before, jbk, dispatched.count("read_file"), wrote))

    # 10) worker 不共享主理人 guard（4 个并发 worker 会互相累加误伤）
    ar2 = rt.AgentRuntime()
    tmp_w = Path(tempfile.mkdtemp(prefix="loop-worker-"))
    (tmp_w / "games/xiangqi").mkdir(parents=True)
    (tmp_w / "games/xiangqi/game.json").write_text("{}", encoding="utf-8")
    from agent.workspace import Build
    ar2.build = Build("loop-worker-test", tmp_w)
    ar2.game_id = "xiangqi"
    ar2.deadline = time.time() + 100

    wsteps = {"i": 0}

    async def fake_client_chat(messages, tools, **kw):
        wsteps["i"] += 1
        return {"content": "", "tool_calls": [
            {"id": f"w{wsteps['i']}-{k}",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": f"w{wsteps['i']}-{k}.json"})}}
            for k in range(3)]}

    orig_disp = rt.dispatch
    orig_chat = rt.CLIENT.chat
    rt.dispatch = fake_dispatch
    rt.CLIENT.chat = fake_client_chat
    try:
        wres = asyncio.run(ar2._worker({"id": "w1", "goal": "读一读", "files": ["a.json"]}))
    finally:
        rt.dispatch = orig_disp
        rt.CLIENT.chat = orig_chat
    check("loop.worker_uses_own_guard",
          wres.get("ok") is True and ar2._loop_guard.readonly_total == 0
          and ar2._loop_guard.epoch == 0
          and ar2._loop_guard.readonly_streak == 0,
          (wres, ar2._loop_guard.snapshot()))
    check("loop.worker_max_steps_unchanged", rt.MAX_WORKER_STEPS == 12,
          rt.MAX_WORKER_STEPS)


def t_loop_guard_main_loop():
    """V4.3.0 主循环级（fake_chat 驱动 _run，与既有 fake_chat 测试同写法）。

    ① 同 key 完全重复调用（注入低阈 guard）→ 精确闸截停：state=error、未发布；
    ② 连续只读 10 次（不同参数）+ write→validate→finish 正常完成（**不误报**）；
    ③ 连续多轮无工具调用 → 不再截停（no-tool=3 已删），预算内不发布、记 error；
    ④ 无工具 + validation ok → 仍自动交付；
    ⑤ persist → loop_guard 快照含 V4.3.0 新字段（recent_jobs 摘要仍只留旧字段）。
    """
    import agent.runtime as rt
    from agent.runtime import LoopGuard
    from agent.workspace import Build, _hash_tree

    tmp = Path(tempfile.mkdtemp(prefix="loop-guard-"))
    (tmp / "games/xiangqi").mkdir(parents=True)
    (tmp / "games/xiangqi/game.json").write_text('{"v": 1}', encoding="utf-8")
    b = Build("loop-guard-test", tmp)
    b.base_hashes = _hash_tree(tmp)

    class FakeSession:
        build_dir = tmp
        game_id = "xiangqi"
        state = {"pieces": []}

        @staticmethod
        def meta():
            return {"name": "无限制象棋", "width": 9, "height": 10,
                    "interaction": "move", "games": [{"id": "xiangqi"}]}

    def _run_job(script_fn, max_steps=None, dup_limit=None):
        counters = {"publish": 0, "validate": 0, "dispatch": 0, "hint": 0}
        orig = (rt.create_build, rt.AgentRuntime._chat, rt.run_validation,
                rt.AgentRuntime._publish, rt.dispatch, rt.MAX_ORCH_STEPS)
        step_no = {"i": 0}

        async def fake_chat(self, messages, who, first=False):
            # V4.3.0：软/硬收敛提示常量已删；只统计预算护栏提示条数（有界、不随步累加）
            counters["hint"] = sum(
                1 for m in messages if m.get("role") == "user"
                and str(m.get("content") or "").startswith("停止继续探索"))
            i = step_no["i"]
            step_no["i"] += 1
            return script_fn(i)

        async def fake_validate(*a, **k):
            counters["validate"] += 1
            return {"ok": True, "errors": [], "warnings": [], "stats": {}, "ms": 0}

        async def fake_pub(self, session, summary):
            counters["publish"] += 1

        async def fake_dispatch(ctx, name, args):
            counters["dispatch"] += 1
            if name == "validate":
                ctx.validation = {"ok": True, "errors": [], "warnings": [], "stats": {}}
                return "OK 校验通过"
            return "ok"

        rt.create_build = lambda base: b
        rt.AgentRuntime._chat = fake_chat
        rt.run_validation = fake_validate
        rt.AgentRuntime._publish = fake_pub
        rt.dispatch = fake_dispatch
        if max_steps:
            rt.MAX_ORCH_STEPS = max_steps
        ar = rt.AgentRuntime()
        # V4.4.6：主循环上界由 budget_policy.max_steps 动态判定，同步注入小步数
        orig_budget_policy = getattr(ar, "budget_policy", None)
        if max_steps:
            ar.budget_policy = replace(ar.budget_policy, max_steps=max_steps)
        # 注入低阈 guard 验主循环 abort 路径（200 边界已在 t_loop_guard 验证）
        if dup_limit is not None:
            ar._loop_guard = LoopGuard(dup_limit_high=dup_limit)
        ar.started_at = time.time()
        ar.deadline = time.time() + 100
        try:
            asyncio.run(ar._run("测试指令", FakeSession()))
        finally:
            (rt.create_build, rt.AgentRuntime._chat, rt.run_validation,
             rt.AgentRuntime._publish, rt.dispatch, rt.MAX_ORCH_STEPS) = orig
            if orig_budget_policy is None:
                del ar.budget_policy
            else:
                ar.budget_policy = orig_budget_policy
        return ar, counters

    # ① 同 key 完全重复调用：注入阈值 6 → 第 6 次 abort（不再有 50 次只读软/硬截停）
    def script_same_read(i):
        return {"content": "", "tool_calls": [
            {"id": f"r{i}",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": "games/xiangqi/same.json"})}}]}

    ar, counters = _run_job(script_same_read, dup_limit=6)
    lg = ar._loop_guard
    err = ar.error or ""
    check("loopjob.repeat_read_aborted",
          ar.state == "error" and lg.aborted is True and lg.should_abort() is True,
          (ar.state, lg.aborted, ar.steps))
    check("loopjob.repeat_read_error_text",
          "判定为卡死循环" in err and "未发布" in err, err)
    check("loopjob.repeat_read_not_published",
          counters["publish"] == 0 and counters["validate"] == 0, counters)
    check("loopjob.repeat_read_steps_bounded",
          ar.steps == 6 and lg.dup_streak_max == 6 and lg.readonly_total == 6,
          (ar.steps, lg.dup_streak_max, lg.readonly_total))
    check("loopjob.loop_guard_warn_emitted",
          any(e.get("kind") == "warn" and "截停" in str(e.get("text")) for e in ar.events),
          [e.get("text") for e in ar.events[-4:]])
    check("loopjob.converge_hints_bounded",
          0 <= counters["hint"] <= 2, counters["hint"])

    # ② 不误报：连续只读 10 次（不同参数）→ write → validate → finish 正常完成
    def script_normal(i):
        if i < 10:
            return {"content": "", "tool_calls": [
                {"id": f"n{i}",
                 "function": {"name": "read_file",
                              "arguments": json.dumps({"path": f"games/xiangqi/n{i}.json"})}}]}
        if i == 10:
            return {"content": "", "tool_calls": [
                {"id": "w1", "function": {"name": "write_file", "arguments": json.dumps(
                    {"path": "games/xiangqi/game.json", "content": "{}"})}}]}
        if i == 11:
            return {"content": "", "tool_calls": [
                {"id": "v1", "function": {"name": "validate", "arguments": "{}"}}]}
        if i == 12:
            return {"content": "", "tool_calls": [
                {"id": "f1", "function": {"name": "finish", "arguments": "{}"}}]}
        return {"content": "", "tool_calls": []}

    ar2, counters2 = _run_job(script_normal)
    lg2 = ar2._loop_guard
    check("loopjob.normal_flow_not_aborted",
          ar2.state == "done" and lg2.aborted is False and (ar2.error or "") == "",
          (ar2.state, ar2.error, lg2.aborted))
    check("loopjob.normal_flow_stats_clean",
          lg2.readonly_max_streak == 1 and lg2.soft_notices == 0
          and lg2.hard_blocked == 0 and lg2.dup_blocked == 0
          and lg2.readonly_streak == 0 and lg2.epoch >= 2,
          lg2.snapshot())
    check("loopjob.normal_flow_progress_tools_ran",
          counters2["dispatch"] >= 13, counters2)

    # ③ 连续 3+ 轮无工具调用 → 不再截停（no-tool=3 已删）：预算内不发布、记 error
    def script_no_tool(i):
        return {"content": "我再想想…", "tool_calls": []}

    ar3, counters3 = _run_job(script_no_tool, max_steps=6)
    lg3 = ar3._loop_guard
    check("loopjob.no_tool_not_aborted",
          ar3.state == "error" and lg3.aborted is False
          and "步数用尽" in (ar3.error or ""),
          (ar3.state, lg3.aborted, lg3.no_tool_streak, ar3.error))
    check("loopjob.no_tool_error_text",
          "本轮改动未发布" in (ar3.error or "")
          and "检测到完全重复调用循环" not in (ar3.error or ""), ar3.error)
    check("loopjob.no_tool_not_published",
          counters3["publish"] == 0 and counters3["validate"] == 0, counters3)

    # ④ 无工具 + validation ok → 保持自动交付（旧行为保留）
    def script_deliver(i):
        if i == 0:
            return {"content": "", "tool_calls": [
                {"id": "v1", "function": {"name": "validate", "arguments": "{}"}}]}
        return {"content": "当前玩法已经是象棋，无需改动", "tool_calls": []}

    ar4, counters4 = _run_job(script_deliver)
    check("loopjob.validation_ok_auto_delivery",
          ar4.state == "done" and "无需改动" in (ar4.summary or "")
          and ar4._loop_guard.aborted is False,
          (ar4.state, ar4.summary, ar4._loop_guard.aborted))
    check("loopjob.validation_ok_warn_auto_deliver_event",
          any("自动交付" in str(e.get("text")) for e in ar4.events),
          [e.get("text") for e in ar4.events[-3:]])

    # ⑤ 可观测性：persist → loop_guard 快照落盘 + recent_jobs 带同名摘要（只含旧字段）
    ar5 = rt.AgentRuntime()
    ar5.job_id = "1700000000200"
    ar5.state = "error"
    for i in range(30):
        ar5._loop_guard.before("read_file", {"path": f"x{i}"})
    ar5.persist()
    d = rt.AgentRuntime.restore("1700000000200") or {}
    lgd = d.get("loop_guard") or {}
    rj = (d.get("recent_jobs") or [{}])[0].get("loop_guard") or {}
    check("loopjob.persisted_snapshot",
          lgd.get("readonly_total") == 30 and lgd.get("readonly_max_streak") == 1
          and lgd.get("dup_streak_max") == 1 and lgd.get("aborted") is False
          and lgd.get("loop_dup_limit_high") == 200
          and {"skills_index_lines", "skills_total", "evolve_last_op"} <= set(lgd)
          and isinstance(lgd.get("no_tool_streak"), int),
          lgd)
    check("loopjob.persisted_snapshot_in_recent_jobs",
          rj.get("readonly_total") == 30 and "abort_reason" in rj
          and "epoch" not in rj and "loop_dup_limit_high" not in rj, rj)
    check("loopjob.persist_keeps_old_fields",
          {"job_id", "state", "summary", "tools", "last_tool_error",
           "validation", "validations", "loop_guard"} <= set(d), sorted(d))


def t_loop_guard_v411():
    """V4.1.1 旧护栏的 V4.3.0 迁移验证：短阈值重复失败 / stale 空转 / 步级截停
    已全部删除。本函数逐条验证「旧行为不再发生」，并保留与护栏无关的留痕/文案测试。

    覆盖：
      ① 同 key 同错 4 次不再第 4 次短路（写类工具永不缓拦）；
      ② 56 次无校验调用不产 stale 提示、不 abort（take_stale_notice 恒空）；
      ③ 写工具调用即清零计数（不论成败），检查类成功推进；
      ④ 正常序列（写→读→写→compile→validate→finish）不触发任何拦截；
      ⑤ 运行时链路：重复 patch_rules 每次都真 dispatch；
      ⑥ 主循环级：patch_rules 空 path 循环 / edit-read 空转都不被护栏截停，
         只按步数预算记 error 且不发布；
      ⑦ 留痕与文案、快照新字段与 recent_jobs 旧字段兼容。
    """
    import agent.runtime as rt
    from agent.complexity import policy_for_tier
    from agent.runtime import LoopGuard
    from agent.workspace import Build, _hash_tree

    check("loop411.constants_sane",
          rt.LOOP_FAIL_REPEAT == 0 and rt.LOOP_STALE_SOFT == 0
          and rt.LOOP_STALE_ABORT == 0 and rt.LOOP_NO_TOOL_LIMIT == 0
          and {"compile_rules", "validate", "finish", "spawn_workers"}
          <= rt.LOOP_CHECK_TOOLS
          and not hasattr(rt, "LOOP_STALE_RESET_TOOLS"),
          (rt.LOOP_FAIL_REPEAT, rt.LOOP_STALE_SOFT, rt.LOOP_STALE_ABORT))

    # ① 重复失败短路已删除：同 key 同错第 4 次仍不拦、不 abort
    g = LoopGuard()
    args = {"path": "defs.x", "value": 1}
    ERR = "ERROR: path 不能为空。必须提供点分路径（首段为语义分区）……"
    before_vals = []
    for _ in range(4):
        before_vals.append(g.before("patch_rules", args))
        g.after_tool("patch_rules", args, ERR)
    check("loop411.fail_repeat_gone",
          all(v is None for v in before_vals)
          and g.before("patch_rules", args) is None
          and g.repeat_blocked == 0 and g.aborted is False,
          (before_vals, g.repeat_blocked, g.aborted))
    # 成功调用 / 换参数 / 换错误签名都不再需要「重置失败计数」——该状态本身已删
    g2 = LoopGuard()
    for _ in range(3):
        g2.before("patch_rules", args)
        g2.after_tool("patch_rules", args, ERR)
    g2.after_tool("patch_rules", args, "OK 已定点 patch games/xiangqi/game.json 的 defs.x")
    check("loop411.fail_count_symbol_removed",
          not hasattr(g2, "_fail_count") and g2.before("patch_rules", args) is None
          and g2.repeat_blocked == 0,
          (hasattr(g2, "_fail_count"), g2.repeat_blocked))
    g3 = LoopGuard()
    for sig in ("ERROR:  A\nB", "ERROR: A   B", "ERROR: A B"):
        g3.before("patch_rules", args)
        g3.after_tool("patch_rules", args, sig)
    check("loop411.fail_sig_change_no_block",
          g3.before("patch_rules", args) is None and g3.repeat_blocked == 0,
          g3.repeat_blocked)
    g3c = LoopGuard()
    for i in range(3):
        g3c.before("patch_rules", {"path": f"defs.x{i}", "value": 1})
        g3c.after_tool("patch_rules", {"path": f"defs.x{i}", "value": 1}, ERR)
    check("loop411.fail_different_args_ok",
          g3c.before("patch_rules", {"path": "defs.other", "value": 1}) is None)

    # ② stale 空转护栏已删除：56 次无校验调用不提示、不 abort
    gs = LoopGuard()
    for i in range(56):
        assert gs.before("write_file", {"path": f"f{i}", "content": "x"}) is None
    check("loop411.stale_gone",
          gs.stale_calls == 0 and gs.take_stale_notice() == ""
          and gs.aborted is False and gs.stale_aborted is False,
          (gs.stale_calls, gs.take_stale_notice(), gs.aborted))
    # 检查类调用（validate / compile / finish）照常不拦，无 stale 可清
    gc = LoopGuard()
    for i in range(45):
        gc.before("patch_rules", {"path": f"defs.x{i}", "value": i})
    assert gc.before("validate", {}) is None
    assert gc.before("compile_rules", {}) is None
    assert gc.before("finish", {}) is None
    check("loop411.check_tools_never_block",
          gc.stale_calls == 0 and gc.aborted is False, gc.snapshot())

    # ③ 写工具调用即清零计数（不论成败）；检查类成功推进 epoch
    ar = rt.AgentRuntime()

    async def fake_mix_dispatch(ctx, name, args):
        if name == "patch_rules":
            return "ERROR: path 不能为空。必须提供点分路径"
        if name == "validate":
            return "FAILED: 校验未通过，先按下面逐条修好"
        if name == "write_file":
            return "OK 已写入 games/xiangqi/game.json"
        return "FILE-BODY"

    orig_disp = rt.dispatch
    rt.dispatch = fake_mix_dispatch
    try:
        async def _pump():
            for _ in range(10):
                await ar._guarded_dispatch(None, "read_file", {"path": "p.json"})
            s_reads, e_reads = ar._loop_guard.readonly_streak, ar._loop_guard.epoch
            # 失败的写调用：V4.3.0 在 before() 即清零（自由度优先，不再"不清零"）
            await ar._guarded_dispatch(None, "patch_rules", {"path": ""})
            s_fail, e_fail = ar._loop_guard.readonly_streak, ar._loop_guard.epoch
            # 成功写：after_tool → on_progress → epoch++
            await ar._guarded_dispatch(None, "write_file",
                                       {"path": "games/xiangqi/game.json", "content": "{}"})
            s_ok, e_ok = ar._loop_guard.readonly_streak, ar._loop_guard.epoch
            return s_reads, e_reads, s_fail, e_fail, s_ok, e_ok

        _pumped = asyncio.run(_pump())
    finally:
        rt.dispatch = orig_disp
    (s_reads, e_reads, s_fail, e_fail, s_ok, e_ok) = _pumped
    # V4.4.6：首次只读调用在 before() 即记一次进展（_last_ro_key 初始为空），
    # 后续 9 次同参不递增；失败写不清 epoch，成功写 after_tool→on_progress 递增。
    check("loop411.write_call_clears_counts_regardless_of_result",
          s_reads == 10 and e_reads == 1 and s_fail == 0
          and e_fail == e_reads and s_ok == 0 and e_ok == e_reads + 1,
          (s_reads, e_reads, s_fail, e_fail, s_ok, e_ok))

    # ④ 正常序列（写→读→写→compile→validate→finish）不触发任何拦截
    gn = LoopGuard()
    seq = [("write_file", {"path": "games/xiangqi/game.json", "content": "{}"},
            "OK 已写入 games/xiangqi/game.json", False),
           ("read_file", {"path": "games/xiangqi/game.json"}, "{\"v\": 1}", True),
           ("write_file", {"path": "games/xiangqi/game.json", "content": "{\"v\":2}"},
            "OK 已写入 games/xiangqi/game.json", False),
           ("compile_rules", {}, "OK 编译通过", False),
           ("validate", {}, "OK 校验通过", False),
           ("finish", {}, "OK 已发布", False)]
    blocked_any = False
    for name, a, res, is_ro in seq:
        if gn.before(name, a) is not None:
            blocked_any = True
            continue
        if is_ro:
            gn.after(name, a, res)
        else:
            gn.after_tool(name, a, res)
        gn.note_step(all_readonly=is_ro)
    check("loop411.normal_sequence_no_block",
          blocked_any is False and gn.aborted is False
          and gn.repeat_blocked == 0 and gn.hard_blocked == 0 and gn.dup_blocked == 0
          and gn.blocked_steps == 0 and gn.soft_notices == 0 and gn.stale_calls == 0,
          gn.snapshot())

    # ⑤ 运行时链路：重复 patch_rules（写工具）每次都真 dispatch，不再第 4 次短路
    ar2 = rt.AgentRuntime()
    seen = {"patch_rules": 0}

    async def fake_rep_dispatch(ctx, name, args):
        seen[name] = seen.get(name, 0) + 1
        if name == "patch_rules":
            return "ERROR: path 不能为空。必须提供点分路径"
        return "ok"

    rt.dispatch = fake_rep_dispatch
    try:
        async def _pump2():
            return [await ar2._guarded_dispatch(
                None, "patch_rules", {"path": "", "value": 1}) for _ in range(4)]

        outs = asyncio.run(_pump2())
    finally:
        rt.dispatch = orig_disp
    check("loop411.runtime_write_never_short_circuits",
          seen["patch_rules"] == 4 and all(o.startswith("ERROR") for o in outs)
          and ar2._loop_guard.repeat_blocked == 0
          and ar2._loop_guard.aborted is False,
          (seen, outs, ar2._loop_guard.repeat_blocked))
    ar2._note_tool("patch_rules", {"path": "", "value": 1}, outs[-1])
    check("loop411.runtime_repeat_blocked_logged_false",
          ar2.tool_log[-1]["ok"] is False, ar2.tool_log[-1])

    # ⑥ 主循环级（fake_chat 驱动 _run）：两种空转都不被护栏截停，只按步数预算记 error
    tmp = Path(tempfile.mkdtemp(prefix="loop-v411-"))
    (tmp / "games/xiangqi").mkdir(parents=True)
    (tmp / "games/xiangqi/game.json").write_text('{"v": 1}', encoding="utf-8")
    b = Build("loop-v411-test", tmp)
    b.base_hashes = _hash_tree(tmp)

    class _FakeSession:
        build_dir = tmp
        game_id = "xiangqi"
        state = {"pieces": []}

        @staticmethod
        def meta():
            return {"name": "无限制象棋", "width": 9, "height": 10,
                    "interaction": "move", "games": [{"id": "xiangqi"}]}

    def _run_job(script_fn, dispatch_fn, max_steps=8):
        counters = {"publish": 0, "validate": 0, "dispatch": 0}
        hints = {"stale": 0}
        orig = (rt.create_build, rt.AgentRuntime._chat, rt.run_validation,
                rt.AgentRuntime._publish, rt.dispatch, rt.MAX_ORCH_STEPS)
        step_no = {"i": 0}

        async def fake_chat(self, messages, who, first=False):
            hints["stale"] = sum(
                1 for m in messages if m.get("role") == "user"
                and str(m.get("content") or "").startswith(
                    "距上次 compile_rules/validate"))
            i = step_no["i"]
            step_no["i"] += 1
            return script_fn(i)

        async def fake_validate(*a, **k):
            counters["validate"] += 1
            return {"ok": True, "errors": [], "warnings": [], "stats": {}, "ms": 0}

        async def fake_pub(self, session, summary):
            counters["publish"] += 1

        async def counting_dispatch(ctx, name, args):
            counters["dispatch"] += 1
            return await dispatch_fn(ctx, name, args)

        rt.create_build = lambda base: b
        rt.AgentRuntime._chat = fake_chat
        rt.run_validation = fake_validate
        rt.AgentRuntime._publish = fake_pub
        rt.dispatch = counting_dispatch
        rt.MAX_ORCH_STEPS = max_steps
        ar_j = rt.AgentRuntime()
        # V4.4.6：主循环上界由 budget_policy.max_steps 动态判定，注入点须同步跟上
        orig_budget_policy = getattr(ar_j, "budget_policy", None)
        ar_j.budget_policy = replace(
            orig_budget_policy if orig_budget_policy is not None
            else policy_for_tier("small"), max_steps=max_steps)
        ar_j.started_at = time.time()
        ar_j.deadline = time.time() + 100
        try:
            asyncio.run(ar_j._run("测试指令", _FakeSession()))
        finally:
            (rt.create_build, rt.AgentRuntime._chat, rt.run_validation,
             rt.AgentRuntime._publish, rt.dispatch, rt.MAX_ORCH_STEPS) = orig
            if orig_budget_policy is None:
                del ar_j.budget_policy
            else:
                ar_j.budget_policy = orig_budget_policy
        return ar_j, counters, hints

    def script_patch_fail(i):
        return {"content": "", "tool_calls": [
            {"id": f"p{i}",
             "function": {"name": "patch_rules",
                          "arguments": json.dumps({"path": "", "value": 1})}}]}

    async def disp_patch_fail(ctx, name, args):
        if name == "patch_rules":
            return "ERROR: path 不能为空。必须提供点分路径（首段为语义分区）……"
        return "ok"

    ar_rep, cnt_rep, _ = _run_job(script_patch_fail, disp_patch_fail)
    lg_rep = ar_rep._loop_guard
    check("loop411.repeat_fail_main_loop_not_aborted",
          ar_rep.state == "error" and lg_rep.aborted is False
          and "步数用尽" in (ar_rep.error or "")
          and cnt_rep["dispatch"] == 8 and cnt_rep["publish"] == 0,
          (ar_rep.state, ar_rep.steps, lg_rep.aborted, cnt_rep))
    check("loop411.repeat_fail_main_loop_error_text",
          "本轮改动未发布" in (ar_rep.error or "")
          and "重复失败调用循环" not in (ar_rep.error or ""), ar_rep.error)

    def script_alt(i):
        if i % 2 == 0:
            return {"content": "", "tool_calls": [
                {"id": f"e{i}",
                 "function": {"name": "edit_file", "arguments": json.dumps(
                     {"path": "games/xiangqi/game.json",
                      "old_string": "v", "new_string": "1"})}}]}
        return {"content": "", "tool_calls": [
            {"id": f"r{i}",
             "function": {"name": "read_file", "arguments": json.dumps(
                 {"path": f"games/xiangqi/g{i}.json"})}}]}

    async def disp_alt(ctx, name, args):
        if name == "edit_file":
            return "OK 已修改 games/xiangqi/game.json"
        return "FILE-BODY"

    ar_st, cnt_st, hints_st = _run_job(script_alt, disp_alt)
    lg_st = ar_st._loop_guard
    check("loop411.stale_main_loop_not_aborted",
          ar_st.state == "error" and lg_st.aborted is False
          and lg_st.stale_aborted is False and lg_st.stale_calls == 0
          and "步数用尽" in (ar_st.error or "") and cnt_st["publish"] == 0,
          (ar_st.state, ar_st.steps, lg_st.stale_calls, lg_st.aborted))
    check("loop411.stale_main_loop_notice_once",
          hints_st["stale"] == 0, hints_st)

    # ⑦ 留痕与文案（与护栏无关，保留原验证）
    ar3 = rt.AgentRuntime()
    ar3._note_tool("patch_rules", {"path": "defs.x", "value": {"a": 1}},
                   "OK 已定点 patch games/xiangqi/game.json 的 defs.x")
    a_pr = ar3.tool_log[-1]["a"]
    check("loop411.trace_patch_rules_path_value",
          "patch_rules path=defs.x" in a_pr and "value=" in a_pr
          and len(a_pr) <= rt.AgentRuntime.TOOL_ARG_MAX, a_pr)
    ar3._note_tool("patch_rules", {"path": "", "value": 1},
                   "ERROR: path 不能为空。必须提供点分路径")
    check("loop411.trace_patch_rules_empty_path_still_logged",
          "patch_rules path=" in ar3.tool_log[-1]["a"] and ar3.tool_log[-1]["ok"] is False,
          ar3.tool_log[-1])
    ar3._note_tool("edit_file", {"path": "games/xiangqi/game.json",
                                 "old_string": "a", "new_string": "b"}, "OK 已修改")
    check("loop411.trace_edit_file_path",
          "path=games/xiangqi/game.json" in ar3.tool_log[-1]["a"], ar3.tool_log[-1])
    ar3._note_tool("write_file", {"path": "games/xiangqi/game.json", "content": "{}"},
                   "OK 已写入")
    check("loop411.trace_write_file_path",
          "path=games/xiangqi/game.json" in ar3.tool_log[-1]["a"], ar3.tool_log[-1])
    # patch_rules 空 path 新文案（真实 dispatch）
    import agent.tools as tools_mod
    from agent.tools import ToolContext
    pdir = Path(tempfile.mkdtemp(prefix="patch-copy-"))
    (pdir / "games/xiangqi").mkdir(parents=True)
    (pdir / "games/xiangqi/game.json").write_text(
        (ROOT / "games/xiangqi/game.json").read_text(encoding="utf-8"), encoding="utf-8")
    pctx = ToolContext(Build("patch-copy-test", pdir), "xiangqi")
    pr = asyncio.run(tools_mod.dispatch(pctx, "patch_rules", {"path": "", "value": 1}))
    check("loop411.patch_rules_empty_path_copy",
          pr.startswith("ERROR: path 不能为空")
          and "必须提供点分路径（首段为语义分区）" in pr
          and 'path="goal.win"' in pr and "get_rules_section" in pr
          and "write_file" in pr and "不要重复发送空 path" in pr,
          pr[:240])
    # selftest「开局无合法动作」末尾恢复建议
    import selftest as sft

    class _DeadEng:
        sides = ["red", "black"]
        interaction = "place"
        rules = type("R", (), {"pieces": {}, "turn": {}})()

        def legal_actions(self, state, side=None, piece_id=None):
            return []

        def candidate_actions(self, state, side=None, piece_id=None):
            return []

    dead_st = {"current_turn": "red", "pieces": [],
               "turn_steps": {"side": "red", "allowed": 1, "used": 0}}
    derrs = sft.opening_no_action_errors(_DeadEng(), dead_st)
    check("loop411.selftest_opening_recovery_advice",
          bool(derrs) and "开局没有任何合法动作" in derrs[0]
          and "修改建议：按上面排查顺序修" in derrs[0]
          and "write_file" in derrs[0] and "整体重写 game.json" in derrs[0],
          (derrs[:1] or [""])[0][-160:])
    # 快照新字段 + 旧字段兼容
    snap = LoopGuard().snapshot()
    need_old = {"readonly_streak", "readonly_max_streak", "readonly_total",
                "dup_blocked", "hard_blocked", "soft_notices", "blocked_steps",
                "aborted", "abort_reason", "no_tool_streak", "epoch"}
    need_new = {"repeat_blocked", "stale_calls", "stale_aborted",
                "skills_index_lines", "skills_total", "evolve_last_op",
                "loop_dup_limit_high", "dup_streak_max"}
    check("loop411.snapshot_new_fields",
          need_old <= set(snap) and need_new <= set(snap),
          sorted(snap))
    ar4 = rt.AgentRuntime()
    ar4.job_id = "1700000000300"
    ar4.state = "error"
    for i in range(3):
        ar4._loop_guard.before("read_file", {"path": f"p{i}"})
    ar4.persist()
    d4 = rt.AgentRuntime.restore("1700000000300") or {}
    lg4_d = d4.get("loop_guard") or {}
    rj4 = (d4.get("recent_jobs") or [{}])[0].get("loop_guard") or {}
    check("loop411.persisted_new_fields",
          lg4_d.get("loop_dup_limit_high") == 200
          and {"skills_index_lines", "skills_total", "evolve_last_op",
               "dup_streak_max"} <= set(lg4_d)
          and "loop_dup_limit_high" not in rj4
          and "skills_total" not in rj4
          and "epoch" not in rj4,
          (lg4_d, rj4))


def t_hot_publish_shape():
    """ENG-P0-032（V4.1.1）：hot_publish 换棋种形态 reset / 同形态热并入保留活局。

    覆盖：
      · 同 shape 发布 → 不 reset，活局棋谱/棋子保留；
      · 同 shape 空局兜底：move_history 空且 current_turn 与先手不一致 → 校正；
      · shape 改变（15×15 五子棋 → 8×8 黑白棋）→ session.reset() 新开局、
        current_turn == first_side、move_history 空、merged["reset"]=True、emit info；
      · 不改上下文笔记；
      · _shape_change_diff 覆盖 棋盘/交互/可行动方/棋子类型/先手 五类差异与不误报。
    """
    import shutil
    import agent.runtime as rt
    from agent import context_notes as cn
    from core.state import GameSession
    from v4_fixtures import gomoku_game, othello_game

    def install(bid, game):
        bdir = RT / "builds" / bid
        dst = bdir / "games" / "xiangqi"
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(ROOT / "games/xiangqi", dst,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (dst / "game.json").write_text(json.dumps(game, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
        (dst / "manifest.json").write_text(json.dumps({
            "id": "xiangqi", "name": game.get("meta", {}).get("name") or "夹具棋",
            "interaction": "place" if any(
                p.get("place") for p in (game.get("pieces") or {}).values()) else "move",
            "config_files": [], "schema": "v4", "rules_file": "game.json",
            "compiler": "core/lang", "engine_api": "Engine", "version": "4.0.0",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        paths.write_active({"build": bid, "game": "xiangqi", "ts": 0})
        return bdir

    orig_active = (paths.ACTIVE_POINTER.read_text(encoding="utf-8")
                   if paths.ACTIVE_POINTER.exists() else "")
    try:
        # ① 起点：五子棋 15×15（place，first=red，空 setup）
        install("hp-shape-a", gomoku_game(15))
        sess = GameSession()
        sess.reset()
        shape_a = rt._session_shape(sess)
        check("hotpub.shape_a_fields",
              shape_a.get("width") == 15 and shape_a.get("height") == 15
              and shape_a.get("interaction") == "place"
              and shape_a.get("sides") == ["red"]
              and shape_a.get("types") == ["stone"]
              and shape_a.get("first") == "red", shape_a)

        # ② 同 shape 再发布（只改规则）→ 不 reset，活局（棋谱/棋子）原样保留
        sess.state["move_history"] = [{"type": "place", "to": [0, 0], "side": "red"}]
        sess._write_state(sess.state)
        sess.state_rev += 1
        install("hp-shape-a2", gomoku_game(15))
        ev = []
        merged = rt.hot_publish(sess, rules_changed=True, layout_changed=False,
                                emit=lambda *a: ev.append(a))
        check("hotpub.same_shape_no_reset",
              merged.get("reset") is False and merged.get("shape_changed") in (None, [])
              and len(sess.state.get("move_history") or []) == 1
              and sess.state.get("current_turn") == "red", merged)
        check("hotpub.same_shape_emits_hot_merge",
              any("已热并入当前对局" in str(e[1]) for e in ev), ev)

        # ③ 同 shape 空局兜底：move_history 为空且 current_turn 与先手不一致 → 校正回先手
        sess.state["move_history"] = []
        sess.state["current_turn"] = "black"
        sess._write_state(sess.state)
        sess.state_rev += 1
        install("hp-shape-a3", gomoku_game(15))
        ev2 = []
        merged2 = rt.hot_publish(sess, rules_changed=False, layout_changed=False,
                                 emit=lambda *a: ev2.append(a))
        check("hotpub.same_shape_empty_turn_fixed",
              merged2.get("reset") is False
              and sess.state.get("current_turn") == "red"
              and any("已校正 current_turn" in str(e[1]) for e in ev2),
              (merged2.get("reset"), sess.state.get("current_turn"), ev2))

        # ④ 换棋种形态（15×15 五子棋 → 8×8 黑白棋）→ session.reset() 切新开局，不清笔记
        cn.save_note("xiangqi", "上一轮笔记：保留我")
        install("hp-shape-b", othello_game())
        ev3 = []
        merged3 = rt.hot_publish(sess, rules_changed=True, layout_changed=True,
                                 emit=lambda *a: ev3.append(a))
        shape_b = rt._session_shape(sess)
        new_state = sess.engine.new_state()
        check("hotpub.shape_change_resets",
              merged3.get("reset") is True and bool(merged3.get("shape_changed"))
              and shape_b.get("width") == 8 and shape_b.get("height") == 8
              and shape_b.get("types") == ["disc"]
              and len(sess.state.get("pieces") or []) == len(new_state.get("pieces") or []) == 4
              and sess.state.get("current_turn") == new_state.get("current_turn") == "red"
              and not (sess.state.get("move_history") or [])
              and sess.state.get("board") == new_state.get("board"),
              (merged3, shape_b, len(sess.state.get("pieces") or [])))
        check("hotpub.shape_change_emit_info",
              any(e[0] == "info" and "棋种结构已改变" in str(e[1])
                  and "已切换为新棋种开局" in str(e[1]) for e in ev3), ev3)
        check("hotpub.shape_change_keeps_notes",
              cn.load_note("xiangqi") == "上一轮笔记：保留我", cn.load_note("xiangqi"))

        # ⑤ _shape_change_diff 覆盖五类差异 + 信息不全不重置
        sa = {"width": 7, "height": 7, "interaction": "place", "sides": ["black"],
              "types": ["stone"], "first": "black"}
        sb = {"width": 7, "height": 7, "interaction": "place", "sides": ["red"],
              "types": ["stone"], "first": "red"}
        d = rt._shape_change_diff(sa, sb)
        check("hotpub.shape_diff_first_and_sides",
              any("先手" in x for x in d) and any("可行动方" in x for x in d)
              and any("交互" in x for x in rt._shape_change_diff(
                  sa, dict(sb, interaction="move")))
              and any("棋盘" in x for x in rt._shape_change_diff(
                  sa, dict(sb, width=9)))
              and any("棋子类型" in x for x in rt._shape_change_diff(
                  sa, dict(sb, types=["disc"])))
              and rt._shape_change_diff(sa, dict(sb, sides=["black"], first="black")) == []
              and rt._shape_change_diff({}, sb) == []
              and rt._shape_change_diff(sa, {"width": 0}) == [], d)
    finally:
        try:
            if orig_active:
                paths.ACTIVE_POINTER.write_text(orig_active, encoding="utf-8")
        except Exception:
            pass


def main() -> int:
    for fn in (t_storage, t_render_and_inject, t_writer_task, t_schedule,
               t_lifecycle_restart, t_lifecycle_rollback, t_noop_finish,
               t_budget_exhausted_no_publish, t_budget_and_tool_log,
               t_eval_rule_tool_path, t_eval_rule_guardrail,
               t_gc_protects_baseline, t_loop_guard, t_loop_guard_main_loop,
               t_loop_guard_v411, t_hot_publish_shape):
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
