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

    check("guard.constants_sane",
          rt.EVAL_RULE_SOFT_STREAK == 10 and rt.EVAL_RULE_HARD_STREAK == 40
          and rt.EVAL_RULE_TOTAL_QUOTA == 60 and rt.EVAL_RULE_DUP_STREAK == 3
          and rt.EVAL_RULE_SOFT_STREAK < rt.EVAL_RULE_HARD_STREAK <= rt.EVAL_RULE_TOTAL_QUOTA,
          (rt.EVAL_RULE_SOFT_STREAK, rt.EVAL_RULE_HARD_STREAK, rt.EVAL_RULE_TOTAL_QUOTA))

    OK_RESULT = json.dumps({"ok": True, "scope": "opening", "side": "red", "value": 32})

    # 1) 连续软阈值：前 9 次无 notice，第 10 次起返回体带 notice（仍是 ok=true 原结果）
    g = EvalRuleGovernor()
    last = ""
    for i in range(9):
        a = {"expr": {"var": f"x{i}"}}          # 不同 expr，避免触发重复拦截
        assert g.before(a) is None
        last = g.after(a, OK_RESULT)
    p9 = json.loads(last)
    check("guard.soft_no_notice_before_threshold", "notice" not in p9, p9)
    a10 = {"expr": {"var": "x9"}}
    blocked = g.before(a10)
    last10 = g.after(a10, OK_RESULT)
    p10 = json.loads(last10)
    check("guard.soft_notice_appended",
          blocked is None and p10.get("ok") is True and p10.get("value") == 32
          and "notice" in p10 and "已连续自测 10 次" in p10["notice"]
          and "validate" in p10["notice"] and "finish" in p10["notice"]
          and "不要逐格穷举" in p10["notice"], p10)
    check("guard.soft_notice_recorded",
          g.streak == 10 and g.total == 10 and "立即 validate() → finish()" in g.last_notice,
          (g.streak, g.total, g.last_notice[:60]))

    # 2) 非 eval_rule 工具调用（编辑/patch/compile/validate）→ 连续计数清零（解除软阈值）
    g.observe_other("patch_rules", writes=1)
    check("guard.other_tool_resets_streak",
          g.streak == 0 and g.dup_streak == 0 and g.total == 10 and g.last_key == "",
          (g.streak, g.total))
    a_after = {"expr": {"var": "x10"}}
    check("guard.other_tool_allows_eval", g.before(a_after) is None, "still blocked")
    no_notice = g.after(a_after, OK_RESULT)
    check("guard.no_notice_after_reset", "notice" not in json.loads(no_notice), no_notice)

    # 3) 连续硬阈值：40 连发 → 第 41 次起软禁用（ok=false、配额文案、不再求值）
    g2 = EvalRuleGovernor()
    for i in range(rt.EVAL_RULE_HARD_STREAK):
        assert g2.before({"expr": {"var": f"y{i}"}}) is None
        g2.after({"expr": {"var": f"y{i}"}}, OK_RESULT)
    check("guard.hard_threshold_reached",
          g2.streak == 40 and g2.total == 40 and g2.quota_exhausted(),
          (g2.streak, g2.total))
    b41 = g2.before({"expr": {"var": "y40"}})
    jb = json.loads(b41) if b41 else {}
    check("guard.hard_block_response",
          jb.get("ok") is False and jb.get("blocked") is True
          and "自测配额已用尽" in str(jb.get("error"))
          and "validate() 并 finish()" in str(jb.get("error")), jb)
    check("guard.hard_block_not_counted",
          g2.total == 40 and g2.blocked_calls == 1, (g2.total, g2.blocked_calls))
    # 非 eval 推进动作解除连续型软禁用（单个连续计数清零，总配额不重置）
    g2.observe_other("write_file", writes=2)
    check("guard.hard_block_lifted_by_edit",
          g2.before({"expr": {"var": "y41"}}) is None and g2.total == 41 and g2.streak == 1,
          (g2.total, g2.streak))
    g2.after({"expr": {"var": "y41"}}, OK_RESULT)

    # 4) 单 job 总配额 60：即使中间穿插编辑（连续计数清零），总量到 60 也不再放行
    g3 = EvalRuleGovernor()
    for round_ in range(6):
        for i in range(10):
            assert g3.before({"expr": {"var": f"z{round_}-{i}"}}) is None
            g3.after({"expr": {"var": f"z{round_}-{i}"}}, OK_RESULT)
        if round_ < 5:
            g3.observe_other("patch_rules", writes=round_ + 1)
    check("guard.total_quota_60_reached",
          g3.total == 60 and g3.streak == 10, (g3.total, g3.streak))
    bq = g3.before({"expr": {"var": "z-final"}})
    jq = json.loads(bq) if bq else {}
    check("guard.total_quota_blocks",
          jq.get("ok") is False and "自测配额已用尽" in str(jq.get("error")), jq)
    g3.observe_other("patch_rules", writes=99)
    bq2 = g3.before({"expr": {"var": "z-final2"}})
    check("guard.total_quota_not_reset_by_edit",
          bq2 is not None and json.loads(bq2).get("ok") is False and g3.total == 60,
          (g3.total, str(bq2)[:80]))

    # 5) 重复检测：同一 (expr+bindings+scope) 第 3 次起直接返回 duplicate（不再求值）
    g4 = EvalRuleGovernor()
    same = {"expr": {"len": {"var": "pieces"}}, "bindings": {"s": "red"}, "scope": "opening"}
    g4.before(same)
    g4.after(same, OK_RESULT)
    g4.before(same)
    r2_ = g4.after(same, OK_RESULT)
    check("guard.dup_first_two_normal",
          "duplicate" not in json.loads(r2_) and g4.dup_streak == 2, g4.dup_streak)
    dup = g4.before(same)
    jd = json.loads(dup) if dup else {}
    check("guard.duplicate_third_short_circuit",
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
    """ENG-P0-030（V4.1 反调用循环）：LoopGuard 纯状态机 + 分发链路单测。

    覆盖：阈值常量 / soft=24 出 notice 不拦 / hard=50 只拦只读且返回 blocked JSON /
    推进类工具永不被拦且 on_progress 解除 hard / dup 第 3 次短路回缓存 + epoch 隔离 /
    不同参数与不同工具不误判 / eval_rule 跳过 dup 但仍计连续 / 缓存与计数有界 /
    note_step + abort / note_no_tool / snapshot 字段 /
    EvalRuleGovernor.observe_other 对只读不清零（收紧）/ 运行时链路与 ok=false 留痕。
    """
    import agent.runtime as rt
    from agent.runtime import EvalRuleGovernor, LoopGuard

    check("loop.constants_sane",
          rt.LOOP_READONLY_SOFT == 24 and rt.LOOP_READONLY_HARD == 50
          and rt.LOOP_DUP_LIMIT == 3 and rt.LOOP_ABORT_AFTER_BLOCKS == 4
          and rt.LOOP_NO_TOOL_LIMIT == 3
          and rt.LOOP_READONLY_SOFT < rt.LOOP_READONLY_HARD,
          (rt.LOOP_READONLY_SOFT, rt.LOOP_READONLY_HARD, rt.LOOP_DUP_LIMIT))

    OK = json.dumps({"ok": True, "content": "file body", "lines": 320})

    # 1) soft=24：前 23 次无 notice，第 24 次附带 notice —— 但**从不拦截**
    g = LoopGuard()
    results = []
    blocked_any = False
    for i in range(rt.LOOP_READONLY_SOFT):
        a = {"path": f"games/xiangqi/f{i}.json"}
        if g.before("read_file", a) is not None:
            blocked_any = True
        results.append(g.after("read_file", a, OK))
    p23, p24 = json.loads(results[-2]), json.loads(results[-1])
    check("loop.soft_no_notice_before_threshold", "notice" not in p23, p23)
    check("loop.soft_notice_at_24_not_blocked",
          blocked_any is False and p24.get("ok") is True and "notice" in p24
          and "24" in p24["notice"] and "validate()/finish()" in p24["notice"]
          and g.readonly_streak == 24 and g.soft_notices == 1
          and g.hard_blocked == 0 and g.dup_blocked == 0,
          (blocked_any, p24.get("notice"), g.soft_notices))
    check("loop.soft_plain_text_notice_appended",
          "notice" not in json.loads(results[0]))

    # 纯文本只读结果（read_file 正文）：soft 后追加一行标记，不改原文主体
    g_txt = LoopGuard()
    for i in range(rt.LOOP_READONLY_SOFT - 1):
        g_txt.before("read_file", {"path": f"t{i}"})
        g_txt.after("read_file", {"path": f"t{i}"}, "LINE1\nLINE2")
    g_txt.before("read_file", {"path": "t-last"})
    txt_out = g_txt.after("read_file", {"path": "t-last"}, "LINE1\nLINE2")
    check("loop.soft_notice_on_plain_text",
          txt_out.startswith("LINE1\nLINE2") and "[loop_guard]" in txt_out,
          txt_out[:120])

    # 2) hard=50：前 50 次仍放行；第 51 次起软禁用（短 JSON，不再 dispatch）
    g2 = LoopGuard()
    none_blocked = True
    for i in range(rt.LOOP_READONLY_HARD):
        a = {"path": f"h{i}.json"}
        if g2.before("read_file", a) is not None:
            none_blocked = False
        g2.after("read_file", a, OK)
    check("loop.hard_first_50_pass",
          none_blocked is True and g2.readonly_streak == 50 and g2.hard_active(),
          (none_blocked, g2.readonly_streak))
    blocked = g2.before("read_file", {"path": "h50.json"})
    jb = json.loads(blocked) if blocked else {}
    check("loop.hard_block_response",
          jb.get("ok") is False and jb.get("blocked") is True
          and jb.get("loop_guard") is True
          and "只读探索已达上限" in str(jb.get("error"))
          and "连续 51 次未推进" in str(jb.get("error"))
          and "validate()/finish()" in str(jb.get("error")),
          jb)
    check("loop.hard_counts_blocked",
          g2.hard_blocked == 1 and g2.readonly_streak == 51
          and g2.readonly_max_streak == 51,
          (g2.hard_blocked, g2.readonly_streak, g2.readonly_max_streak))
    # hard 下**所有**只读工具一律被拦（不只 eval_rule）
    check("loop.hard_blocks_every_readonly_tool",
          all(g2.before(n, {"path": "p", "goal": "g"}) is not None
              for n in rt.READ_ONLY_TOOLS),
          sorted(rt.READ_ONLY_TOOLS))
    # 推进类工具**永不被拦**（不死锁）
    prog_tools = ("write_file", "edit_file", "delete_file", "patch_rules",
                  "patch_config", "register_plugin", "compile_rules",
                  "validate", "finish", "spawn_workers", "report")
    check("loop.progress_tools_never_blocked",
          all(g2.before(n, {"path": "p"}) is None for n in prog_tools), prog_tools)
    # on_progress：清零连续计数、epoch++、解除 hard
    g2.on_progress("write_file")
    check("loop.on_progress_lifts_hard",
          g2.hard_active() is False and g2.readonly_streak == 0 and g2.epoch == 1
          and g2.before("read_file", {"path": "h-after.json"}) is None,
          (g2.hard_active(), g2.readonly_streak, g2.epoch))

    # 3) dup：同一 (工具 + 规范化参数) 第 3 次起直接回缓存结果
    g3 = LoopGuard()
    args = {"path": "games/xiangqi/game.json", "start": 1, "end": 40}
    r1 = json.dumps({"ok": True, "value": 42})
    b1 = g3.before("read_file", args)
    g3.after("read_file", args, r1)
    b2 = g3.before("read_file", args)
    g3.after("read_file", args, r1)
    b3 = g3.before("read_file", args)
    j3 = json.loads(b3) if b3 else {}
    check("loop.dup_third_short_circuit",
          b1 is None and b2 is None and j3.get("duplicate") is True
          and j3.get("value") == 42 and j3.get("ok") is True
          and "请勿重复读取" in str(j3.get("notice"))
          and g3.dup_blocked == 1, j3)
    # 参数顺序无关（键序不同 = 同一调用）
    g3b = LoopGuard()
    g3b.before("read_file", {"path": "a.json", "start": 1})
    g3b.after("read_file", {"path": "a.json", "start": 1}, r1)
    g3b.before("read_file", {"start": 1, "path": "a.json"})
    g3b.after("read_file", {"start": 1, "path": "a.json"}, r1)
    check("loop.dup_key_is_key_order_free",
          g3b.before("read_file", {"path": "a.json", "start": 1}) is not None
          and g3b.dup_blocked == 1, g3b.dup_blocked)
    # 不同参数 / 不同工具不误判
    check("loop.dup_different_args_ok",
          g3.before("read_file", {"path": "games/xiangqi/other.json"}) is None)
    check("loop.dup_different_tool_ok",
          g3.before("grep", dict(args)) is None)
    # epoch 变化后重新计（合法重读不受影响）
    g3.on_progress("patch_rules")
    check("loop.dup_reset_by_progress",
          g3.before("read_file", args) is None and g3.epoch == 1, g3.epoch)

    # eval_rule 的 dup 交给 EvalRuleGovernor（这里跳过，但仍计入连续只读）
    g4 = LoopGuard()
    same = {"expr": {"len": {"var": "pieces"}}}
    eval_ok = all(g4.before("eval_rule", same) is None for _ in range(6))
    check("loop.eval_rule_dup_skipped_but_counted",
          eval_ok is True and g4.readonly_streak == 6 and g4.dup_blocked == 0
          and g4.readonly_total == 6,
          (eval_ok, g4.readonly_streak, g4.dup_blocked))

    # 4) 缓存与计数有界（不无限占内存）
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

    # 5) note_step / abort：只有「已进 hard + 整步只读」才计步
    g6 = LoopGuard()
    for _ in range(10):
        g6.note_step(all_readonly=True, progressed=False)
    check("loop.steps_not_counted_before_hard",
          g6.blocked_steps == 0 and g6.aborted is False, g6.blocked_steps)
    for i in range(rt.LOOP_READONLY_HARD + 1):
        g6.before("read_file", {"path": f"s{i}"})
    for _ in range(rt.LOOP_ABORT_AFTER_BLOCKS - 1):
        g6.note_step(all_readonly=True, progressed=False)
    check("loop.abort_not_before_4_steps",
          g6.blocked_steps == rt.LOOP_ABORT_AFTER_BLOCKS - 1
          and g6.aborted is False, (g6.blocked_steps, g6.aborted))
    g6.note_step(all_readonly=True, progressed=False)
    check("loop.abort_after_4_blocked_steps",
          g6.aborted is True and g6.should_abort() is True and g6.abort_check() is True
          and "检测到只读调用循环，已自动截停" in g6.abort_reason
          and "本轮改动未发布，当前版本保持不变" in g6.abort_reason,
          g6.abort_reason)
    # 有推进动作的回合把连续 blocked_steps 清零（防误报）
    g7 = LoopGuard()
    for i in range(rt.LOOP_READONLY_HARD + 1):
        g7.before("read_file", {"path": f"u{i}"})
    for _ in range(rt.LOOP_ABORT_AFTER_BLOCKS - 1):
        g7.note_step(all_readonly=True, progressed=False)
    g7.note_step(all_readonly=False, progressed=True)
    check("loop.progress_step_resets_blocked_steps",
          g7.blocked_steps == 0 and g7.aborted is False, g7.blocked_steps)

    # 6) note_no_tool：3 轮无工具；validation ok 时旧行为（不计数、不中止）
    g8 = LoopGuard()
    check("loop.no_tool_counts",
          g8.note_no_tool(False) is False and g8.no_tool_streak == 1,
          g8.no_tool_streak)
    g8.note_no_tool(False)
    third = g8.note_no_tool(False)
    check("loop.no_tool_three_aborts",
          third is True and g8.aborted is True
          and "模型连续多轮未调用工具，已中止（无进展循环）" in g8.abort_reason,
          g8.abort_reason)
    g9 = LoopGuard()
    check("loop.no_tool_validation_ok_keeps_old_behavior",
          g9.note_no_tool(True) is False and g9.no_tool_streak == 0
          and g9.aborted is False, (g9.no_tool_streak, g9.aborted))
    # note_step（有工具调用的回合）把无工具连续计数清零
    g9.note_no_tool(False)
    g9.note_step(all_readonly=True, progressed=False)
    check("loop.note_step_resets_no_tool_streak", g9.no_tool_streak == 0,
          g9.no_tool_streak)

    need = {"readonly_streak", "readonly_max_streak", "readonly_total",
            "dup_blocked", "hard_blocked", "soft_notices", "blocked_steps",
            "aborted", "abort_reason", "no_tool_streak"}
    check("loop.snapshot_fields", need <= set(LoopGuard().snapshot()),
          sorted(LoopGuard().snapshot()))

    # 7) EvalRuleGovernor.observe_other 收紧：只读穿插不清零 eval 连续计数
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

    # 8) 运行时链路：_run_tool → _guarded_dispatch（hard 拦下不再 dispatch、留痕 ok=false）
    ar = rt.AgentRuntime()
    dispatched = []

    async def fake_dispatch(ctx, name, args):
        dispatched.append(name)
        return "ok"

    orig_disp = rt.dispatch
    rt.dispatch = fake_dispatch
    try:
        async def _pump():
            for i in range(rt.LOOP_READONLY_HARD):
                await ar._run_tool(None, {"id": f"c{i}", "name": "read_file",
                                          "args": {"path": f"p{i}.json"}})
            blocked = await ar._run_tool(None, {"id": "cX", "name": "read_file",
                                                "args": {"path": "pX.json"}})
            wrote = await ar._run_tool(None, {"id": "cW", "name": "write_file",
                                              "args": {"path": "pW.json"}})
            again = await ar._run_tool(None, {"id": "cY", "name": "read_file",
                                              "args": {"path": "pY.json"}})
            return blocked, wrote, again

        blocked, wrote, again = asyncio.run(_pump())
    finally:
        rt.dispatch = orig_disp
    jbk = json.loads(blocked) if blocked else {}
    check("loop.runtime_hard_block_skips_dispatch",
          jbk.get("blocked") is True and jbk.get("loop_guard") is True
          and dispatched.count("read_file") == rt.LOOP_READONLY_HARD + 1
          and wrote == "ok" and again == "ok",
          (jbk, dispatched.count("read_file"), wrote, again))
    check("loop.runtime_blocked_logged_ok_false",
          any(t["n"] == "read_file" and t["ok"] is False for t in ar.tool_log[-3:]),
          ar.tool_log[-3:])
    check("loop.runtime_progress_lifts_hard",
          ar._loop_guard.hard_active() is False
          and ar._loop_guard.readonly_streak == 1 and ar._loop_guard.epoch == 1,
          (ar._loop_guard.readonly_streak, ar._loop_guard.epoch))

    # 9) worker 不共享主理人 guard（4 个并发 worker 会互相累加误伤）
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
    """ENG-P0-030 主循环级（fake_chat 驱动 _run，与既有 fake_chat 测试同写法）。

    ① 只读循环 → 4 步内自动截停：state=error、未发布、loop_guard.aborted；
    ② 连续只读 10 次后 write→validate→finish 正常完成（**不误报**）；
    ③ 连续 3 轮无工具调用 → 中止 error 且不发布；
    ④ 无工具 + validation ok → 仍按旧行为自动交付。
    """
    import agent.runtime as rt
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

    def _run_job(script_fn, max_steps=None):
        counters = {"publish": 0, "validate": 0, "dispatch": 0,
                    "soft_hint": 0, "hard_hint": 0}
        orig = (rt.create_build, rt.AgentRuntime._chat, rt.run_validation,
                rt.AgentRuntime._publish, rt.dispatch, rt.MAX_ORCH_STEPS)
        step_no = {"i": 0}

        async def fake_chat(self, messages, who, first=False):
            # 记录主循环向 messages 注入的收敛提示条数（防止每步都追加撑大上下文）
            counters["soft_hint"] = sum(
                1 for m in messages if m.get("role") == "user"
                and str(m.get("content") or "").startswith("你已连续"))
            counters["hard_hint"] = sum(
                1 for m in messages if m.get("role") == "user"
                and m.get("content") == rt.LOOP_HARD_USER_MSG)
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
        ar.started_at = time.time()
        ar.deadline = time.time() + 100
        try:
            asyncio.run(ar._run("测试指令", FakeSession()))
        finally:
            (rt.create_build, rt.AgentRuntime._chat, rt.run_validation,
             rt.AgentRuntime._publish, rt.dispatch, rt.MAX_ORCH_STEPS) = orig
        return ar, counters

    # ① 只读循环：50 次后硬拦，4 步内截停
    def script_readonly(i):
        return {"content": "", "tool_calls": [
            {"id": f"r{i}",
             "function": {"name": "read_file",
                          "arguments": json.dumps({"path": f"games/xiangqi/r{i}.json"})}}]}

    ar, counters = _run_job(script_readonly)
    lg = ar._loop_guard
    err = ar.error or ""
    check("loopjob.readonly_loop_aborted",
          ar.state == "error" and lg.aborted is True,
          (ar.state, lg.aborted, ar.steps))
    check("loopjob.readonly_loop_error_text",
          "检测到只读调用循环，已自动截停" in err and "未推进" in err
          and "本轮改动未发布，当前版本保持不变" in err, err)
    check("loopjob.readonly_loop_not_published",
          counters["publish"] == 0 and counters["validate"] == 0, counters)
    check("loopjob.readonly_loop_steps_bounded",
          rt.LOOP_READONLY_HARD <= ar.steps
          <= rt.LOOP_READONLY_HARD + rt.LOOP_ABORT_AFTER_BLOCKS
          and lg.blocked_steps >= rt.LOOP_ABORT_AFTER_BLOCKS
          and lg.hard_blocked >= 1 and lg.readonly_total == ar.steps,
          (ar.steps, lg.blocked_steps, lg.hard_blocked, lg.readonly_total))
    check("loopjob.readonly_loop_warn_emitted",
          any(e.get("kind") == "warn" and "只读" in str(e.get("text")) for e in ar.events),
          [e.get("text") for e in ar.events[-4:]])
    check("loopjob.converge_hints_injected_but_capped",
          1 <= counters["soft_hint"] <= rt.LOOP_HINT_MAX
          and 1 <= counters["hard_hint"] <= rt.LOOP_HINT_MAX,
          (counters["soft_hint"], counters["hard_hint"]))

    # ② 不误报：连续只读 10 次 → write → validate → finish 正常完成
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
          lg2.readonly_max_streak == 10 and lg2.soft_notices == 0
          and lg2.hard_blocked == 0 and lg2.dup_blocked == 0
          and lg2.readonly_streak == 0 and lg2.epoch >= 2,
          lg2.snapshot())
    check("loopjob.normal_flow_progress_tools_ran",
          counters2["dispatch"] >= 13, counters2)

    # ③ 连续 3 轮无工具调用 → 中止 error 且不发布
    def script_no_tool(i):
        return {"content": "我再想想…", "tool_calls": []}

    ar3, counters3 = _run_job(script_no_tool)
    lg3 = ar3._loop_guard
    check("loopjob.no_tool_aborted",
          ar3.state == "error" and lg3.aborted is True
          and lg3.no_tool_streak == rt.LOOP_NO_TOOL_LIMIT
          and ar3.steps == rt.LOOP_NO_TOOL_LIMIT,
          (ar3.state, lg3.no_tool_streak, ar3.steps))
    check("loopjob.no_tool_error_text",
          "模型连续多轮未调用工具，已中止（无进展循环）" in (ar3.error or "")
          and "未发布" in (ar3.error or ""), ar3.error)
    check("loopjob.no_tool_not_published",
          counters3["publish"] == 0 and counters3["validate"] == 0, counters3)

    # ④ 无工具 + validation ok → 保持旧行为「模型给出结论，自动交付」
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

    # 可观测性：persist → loop_guard 快照落盘 + recent_jobs 带同名摘要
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
          lgd.get("readonly_streak") == 30 and lgd.get("readonly_total") == 30
          and lgd.get("readonly_max_streak") == 30 and lgd.get("aborted") is False
          and isinstance(lgd.get("no_tool_streak"), int),
          lgd)
    check("loopjob.persisted_snapshot_in_recent_jobs",
          rj.get("readonly_streak") == 30 and "abort_reason" in rj
          and "epoch" not in rj, rj)
    check("loopjob.persist_keeps_old_fields",
          {"job_id", "state", "summary", "tools", "last_tool_error",
           "validation", "validations", "loop_guard"} <= set(d), sorted(d))


def t_loop_guard_v411():
    """ENG-P0-032（V4.1.1）：LoopGuard 覆盖写类失败循环 / 无校验空转 / 文案留痕。

    覆盖：
      ① 同 key 同错 3 次后第 4 次短路（不再 dispatch）+ 成功调用重置 + 换签名重置 +
         空白折叠；短路计入 blocked_steps，连续 4 步 → aborted；
      ② 非校验调用 39 不提示 / 40 提示（每 job 最多 1 次）/ 55 不 abort / 56 abort；
      ③ validate/compile/finish 调用清零 stale（无论成败）；
      ④ 正常序列（写→读→写→compile→validate→finish）不触发任何拦截；
      ⑤ dispatch 失败的写调用不清只读 streak / 不 epoch++；成功写 / 检查类才推进；
      ⑥ 主循环级：C2 型 patch_rules 空 path 循环 ~7 步截停；C2b 型 edit/read 空转 56 步截停；
      ⑦ 留痕与文案：_note_tool 记 path/value、patch_rules 空 path 新文案、
         selftest 恢复建议、快照新字段。
    """
    import agent.runtime as rt
    from agent.runtime import LoopGuard
    from agent.workspace import Build, _hash_tree

    check("loop411.constants_sane",
          rt.LOOP_FAIL_REPEAT == 3 and rt.LOOP_STALE_SOFT == 40
          and rt.LOOP_STALE_ABORT == 56
          and rt.LOOP_STALE_SOFT < rt.LOOP_STALE_ABORT
          and {"compile_rules", "validate", "finish", "spawn_workers"}
          <= rt.LOOP_CHECK_TOOLS
          and rt.LOOP_STALE_RESET_TOOLS == {"compile_rules", "validate", "finish"},
          (rt.LOOP_FAIL_REPEAT, rt.LOOP_STALE_SOFT, rt.LOOP_STALE_ABORT))

    # ① 重复失败短路：同 key 同错 3 次后第 4 次起 before 直接短路口（不再 dispatch）
    g = LoopGuard()
    args = {"path": "defs.x", "value": 1}
    ERR = "ERROR: path 不能为空。必须提供点分路径（首段为语义分区）……"
    before_vals = []
    for _ in range(3):
        before_vals.append(g.before("patch_rules", args))
        g.after_tool("patch_rules", args, ERR)
    check("loop411.fail_repeat_first_three_pass",
          all(v is None for v in before_vals) and g.repeat_blocked == 0
          and g.readonly_streak == 0 and g.epoch == 0,
          (before_vals, g.repeat_blocked, g.epoch))
    b4 = g.before("patch_rules", args)
    j4 = json.loads(b4) if b4 else {}
    check("loop411.fail_repeat_fourth_short_circuit",
          j4.get("ok") is False and j4.get("blocked") is True
          and j4.get("loop_guard") is True
          and "同一调用已连续 3 次返回相同错误" in str(j4.get("error"))
          and "write_file" in str(j4.get("error"))
          and j4.get("repeat") == 3 and g.repeat_blocked == 1,
          (j4, g.repeat_blocked))
    # 成功调用重置失败计数（同一 key 重新计）
    g2 = LoopGuard()
    for _ in range(3):
        g2.before("patch_rules", args)
        g2.after_tool("patch_rules", args, ERR)
    g2.after_tool("patch_rules", args, "OK 已定点 patch games/xiangqi/game.json 的 defs.x")
    check("loop411.fail_repeat_reset_by_success",
          g2.before("patch_rules", args) is None and g2._fail_count == {},
          (g2.repeat_blocked, g2._fail_count))
    # 换错误签名 / 换参数 → 重新计（不误判）
    g3 = LoopGuard()
    g3.before("patch_rules", args)
    g3.after_tool("patch_rules", args, "ERROR: 第一种错误")
    g3.before("patch_rules", args)
    g3.after_tool("patch_rules", args, "ERROR: 第二种错误")
    g3.before("patch_rules", args)
    g3.after_tool("patch_rules", args, "ERROR: 第二种错误")
    check("loop411.fail_repeat_sig_change_resets",
          g3.before("patch_rules", args) is None and g3.repeat_blocked == 0,
          (g3._fail_count, g3.repeat_blocked))
    # 折叠空白：换行/多空格视为同一签名
    g3b = LoopGuard()
    for sig in ("ERROR:  A\nB", "ERROR: A   B", "ERROR: A B"):
        g3b.before("patch_rules", args)
        g3b.after_tool("patch_rules", args, sig)
    check("loop411.fail_repeat_whitespace_folded",
          g3b.before("patch_rules", args) is not None and g3b.repeat_blocked == 1,
          g3b.repeat_blocked)
    # 不同参数 = 不同 key（不误判）
    g3c = LoopGuard()
    for i in range(3):
        g3c.before("patch_rules", {"path": f"defs.x{i}", "value": 1})
        g3c.after_tool("patch_rules", {"path": f"defs.x{i}", "value": 1}, ERR)
    check("loop411.fail_repeat_different_args_ok",
          g3c.before("patch_rules", {"path": "defs.other", "value": 1}) is None,
          g3c.repeat_blocked)
    # 被短路计入 blocked_steps：连续 4 步 → aborted（重复失败文案）
    g5 = LoopGuard()
    for _ in range(3):
        g5.before("patch_rules", args)
        g5.after_tool("patch_rules", args, ERR)
    for _ in range(rt.LOOP_ABORT_AFTER_BLOCKS - 1):
        assert g5.before("patch_rules", args) is not None
        g5.note_step(all_readonly=False)
    check("loop411.fail_repeat_blocked_steps_not_abort_yet",
          g5.blocked_steps == rt.LOOP_ABORT_AFTER_BLOCKS - 1 and g5.aborted is False,
          (g5.blocked_steps, g5.aborted))
    assert g5.before("patch_rules", args) is not None
    g5.note_step(all_readonly=False)
    check("loop411.fail_repeat_aborts_after_4_blocked_steps",
          g5.aborted is True and g5.abort_check() is True
          and "重复失败调用循环，已自动截停" in g5.abort_reason
          and "本轮改动未发布，当前版本保持不变" in g5.abort_reason,
          g5.abort_reason)

    # ② 无校验空转：39 不提示 / 40 提示（每 job 1 次）/ 55 不 abort / 56 abort
    gs = LoopGuard()
    for i in range(39):
        check_ok = gs.before("write_file", {"path": f"f{i}", "content": "x"}) is None
        assert check_ok
    check("loop411.stale_no_notice_at_39",
          gs.stale_calls == 39 and gs.stale_notice == "" and gs.aborted is False
          and gs.stale_aborted is False, (gs.stale_calls, gs.aborted))
    gs.before("write_file", {"path": "f39", "content": "x"})
    tip = gs.take_stale_notice()
    check("loop411.stale_soft_notice_at_40",
          gs.stale_calls == 40 and tip
          and "距上次 compile_rules/validate 已连续 40 次工具调用未见校验" in tip
          and "compile_rules()→validate()" in tip
          and gs.take_stale_notice() == "" and gs.aborted is False,
          (gs.stale_calls, tip))
    for i in range(40, 55):
        gs.before("write_file", {"path": f"f{i}", "content": "x"})
    check("loop411.stale_no_abort_at_55",
          gs.stale_calls == 55 and gs.aborted is False and gs.stale_aborted is False
          and gs.take_stale_notice() == "",
          (gs.stale_calls, gs.aborted))
    gs.before("write_file", {"path": "f55", "content": "x"})
    check("loop411.stale_abort_at_56",
          gs.stale_calls == 56 and gs.aborted is True and gs.stale_aborted is True
          and "长时间未重新校验（连续 56 次工具调用无 compile/validate）" in gs.abort_reason
          and "疑似空转循环，已截停" in gs.abort_reason
          and "本轮改动未发布，当前版本保持不变" in gs.abort_reason,
          (gs.stale_calls, gs.abort_reason))

    # ③ validate / compile / finish 调用（无论成败）清零 stale
    gc = LoopGuard()
    for i in range(45):
        gc.before("patch_rules", {"path": f"defs.x{i}", "value": i})
    check("loop411.stale_reaches_soft", gc.stale_calls == 45 and gc.stale_notice != "",
          gc.stale_calls)
    assert gc.before("validate", {}) is None
    check("loop411.stale_reset_by_validate", gc.stale_calls == 0, gc.stale_calls)
    for i in range(30):
        gc.before("read_file", {"path": f"r{i}"})
    check("loop411.stale_counts_readonly_too", gc.stale_calls == 30, gc.stale_calls)
    assert gc.before("compile_rules", {}) is None
    check("loop411.stale_reset_by_compile", gc.stale_calls == 0, gc.stale_calls)
    for i in range(20):
        gc.before("patch_rules", {"path": f"defs.y{i}", "value": i})
    assert gc.before("finish", {}) is None
    check("loop411.stale_reset_by_finish",
          gc.stale_calls == 0 and gc.aborted is False, gc.stale_calls)
    # 失败的 validate（FAILED）同样清零 stale（无论成败）
    gf = LoopGuard()
    for i in range(10):
        gf.before("patch_rules", {"path": f"defs.z{i}", "value": i})
    assert gf.before("validate", {}) is None
    gf.after_tool("validate", {}, "FAILED: 校验未通过，先按下面逐条修好")
    check("loop411.stale_reset_by_failed_validate",
          gf.stale_calls == 0 and gf.readonly_streak == 0 and gf.aborted is False,
          (gf.stale_calls, gf.readonly_streak))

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

    # ⑤ dispatch 失败的写调用不清只读 streak / 不 epoch++；成功写与检查类才推进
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
            for i in range(10):
                await ar._guarded_dispatch(None, "read_file", {"path": f"p{i}.json"})
            st_after_reads, ep_after_reads = (ar._loop_guard.readonly_streak,
                                              ar._loop_guard.epoch)
            # 失败的写调用：不清零只读 streak、不 epoch++
            await ar._guarded_dispatch(None, "patch_rules", {"path": ""})
            st_after_fail, ep_after_fail = (ar._loop_guard.readonly_streak,
                                            ar._loop_guard.epoch)
            # 成功写：清零 + epoch++
            await ar._guarded_dispatch(None, "write_file",
                                       {"path": "games/xiangqi/game.json", "content": "{}"})
            st_after_ok, ep_after_ok = (ar._loop_guard.readonly_streak,
                                        ar._loop_guard.epoch)
            # 再读 2 次 → 失败的 validate（检查类）→ 清零只读 streak
            await ar._guarded_dispatch(None, "read_file", {"path": "q1.json"})
            await ar._guarded_dispatch(None, "read_file", {"path": "q2.json"})
            st_before_check = ar._loop_guard.readonly_streak
            await ar._guarded_dispatch(None, "validate", {})
            st_after_check = ar._loop_guard.readonly_streak
            return (st_after_reads, ep_after_reads, st_after_fail, ep_after_fail,
                    st_after_ok, ep_after_ok, st_before_check, st_after_check)

        _pumped = asyncio.run(_pump())
    finally:
        rt.dispatch = orig_disp
    (s_reads, e_reads, s_fail, e_fail, s_ok, e_ok, s_pre_chk, s_post_chk) = _pumped
    check("loop411.failed_write_does_not_reset_streak",
          s_reads == 10 and s_fail == 10 and e_fail == e_reads,
          (s_reads, s_fail, e_reads, e_fail))
    check("loop411.success_write_progresses",
          s_ok == 0 and e_ok == e_reads + 1, (s_ok, s_reads, e_ok, e_reads))
    check("loop411.failed_check_resets_readonly_streak",
          s_pre_chk == 2 and s_post_chk == 0, (s_pre_chk, s_post_chk))

    # 运行时链路：同一调用同错 3 次后第 4 次不再 dispatch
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
            outs = []
            for _ in range(4):
                outs.append(await ar2._guarded_dispatch(
                    None, "patch_rules", {"path": "", "value": 1}))
            return outs

        outs = asyncio.run(_pump2())
    finally:
        rt.dispatch = orig_disp
    j_last = json.loads(outs[-1])
    check("loop411.runtime_repeat_short_circuit",
          seen["patch_rules"] == 3 and j_last.get("blocked") is True
          and j_last.get("loop_guard") is True
          and "同一调用已连续 3 次返回相同错误" in str(j_last.get("error"))
          and ar2._loop_guard.repeat_blocked == 1
          and ar2._loop_guard.aborted is False,
          (seen, j_last, ar2._loop_guard.repeat_blocked))
    ar2._note_tool("patch_rules", {"path": "", "value": 1}, outs[-1])
    check("loop411.runtime_repeat_blocked_logged_false",
          ar2.tool_log[-1]["ok"] is False, ar2.tool_log[-1])

    # ⑥ 主循环级（fake_chat 驱动 _run）：
    #   a) C2 型：patch_rules 空 path 每次 ERROR → 3 次失败 + 4 步短路 → 截停不发布
    #   b) C2b 型：edit_file / read_file 交替成功但一直不 validate → 56 次调用截停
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

    def _run_job(script_fn, dispatch_fn):
        counters = {"publish": 0, "validate": 0, "dispatch": 0}
        hints = {"stale": 0}
        orig = (rt.create_build, rt.AgentRuntime._chat, rt.run_validation,
                rt.AgentRuntime._publish, rt.dispatch)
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
        ar_j = rt.AgentRuntime()
        ar_j.started_at = time.time()
        ar_j.deadline = time.time() + 100
        try:
            asyncio.run(ar_j._run("测试指令", _FakeSession()))
        finally:
            (rt.create_build, rt.AgentRuntime._chat, rt.run_validation,
             rt.AgentRuntime._publish, rt.dispatch) = orig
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
    err_rep = ar_rep.error or ""
    check("loop411.repeat_fail_main_loop_aborts",
          ar_rep.state == "error" and lg_rep.aborted is True
          and lg_rep.repeat_blocked >= rt.LOOP_ABORT_AFTER_BLOCKS
          and ar_rep.steps == rt.LOOP_FAIL_REPEAT + rt.LOOP_ABORT_AFTER_BLOCKS
          and cnt_rep["dispatch"] == rt.LOOP_FAIL_REPEAT,
          (ar_rep.state, ar_rep.steps, lg_rep.repeat_blocked, cnt_rep))
    check("loop411.repeat_fail_main_loop_error_text",
          "重复失败调用循环，已自动截停" in err_rep
          and "本轮改动未发布，当前版本保持不变" in err_rep, err_rep)
    check("loop411.repeat_fail_main_loop_not_published",
          cnt_rep["publish"] == 0 and cnt_rep["validate"] == 0, cnt_rep)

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
    err_st = ar_st.error or ""
    check("loop411.stale_main_loop_aborts",
          ar_st.state == "error" and lg_st.stale_aborted is True
          and lg_st.aborted is True
          and lg_st.stale_calls == rt.LOOP_STALE_ABORT
          and ar_st.steps == rt.LOOP_STALE_ABORT,
          (ar_st.state, ar_st.steps, lg_st.stale_calls, lg_st.aborted))
    check("loop411.stale_main_loop_error_text",
          "长时间未重新校验（连续 56 次工具调用无 compile/validate）" in err_st
          and "疑似空转循环，已截停" in err_st
          and "本轮改动未发布，当前版本保持不变" in err_st, err_st)
    check("loop411.stale_main_loop_notice_once",
          hints_st["stale"] == 1, hints_st)
    check("loop411.stale_main_loop_not_published",
          cnt_st["publish"] == 0 and cnt_st["validate"] == 0, cnt_st)

    # ⑦ 留痕与文案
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
    check("loop411.snapshot_new_fields",
          need_old <= set(snap)
          and {"repeat_blocked", "stale_calls", "stale_aborted"} <= set(snap),
          sorted(snap))
    ar4 = rt.AgentRuntime()
    ar4.job_id = "1700000000300"
    ar4.state = "error"
    lg4 = LoopGuard()
    for _ in range(3):
        lg4.before("patch_rules", {"path": "", "value": 1})
        lg4.after_tool("patch_rules", {"path": "", "value": 1}, "ERROR: x")
    lg4.before("patch_rules", {"path": "", "value": 1})
    ar4._loop_guard = lg4
    ar4.persist()
    d4 = rt.AgentRuntime.restore("1700000000300") or {}
    lg4_d = d4.get("loop_guard") or {}
    rj4 = (d4.get("recent_jobs") or [{}])[0].get("loop_guard") or {}
    check("loop411.persisted_new_fields",
          lg4_d.get("repeat_blocked") == 1 and lg4_d.get("stale_calls") == 3
          and lg4_d.get("stale_aborted") is False
          and rj4.get("repeat_blocked") == 1 and "stale_calls" in rj4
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
