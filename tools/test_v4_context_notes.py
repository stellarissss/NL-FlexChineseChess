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

    # 滚动留痕（ENG-P0-022）：连续 7 个 job 各 persist 一次 → recent_jobs 只留最近 5 个
    # （最新在前），每项都带 tools/last_tool_error/state/summary/ts；早期的被淘汰。
    ar.job_id = "1700000000000"
    ar.persist()  # 先让当前 job 进入 recent_jobs，后面 7 个把它挤出去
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
    want_ids = [f"17000000000{i}" for i in (7, 6, 5, 4, 3)]
    check("toollog.recent_jobs_roll",
          isinstance(rj, list) and len(rj) == rt.RECENT_JOBS_KEEP == 5
          and [x.get("job_id") for x in rj] == want_ids
          and all({"tools", "last_tool_error", "state", "summary", "ts"} <= set(x)
                  for x in rj)
          and len(rj[0].get("tools") or []) == 2
          and "E7" in str(rj[0].get("last_tool_error"))
          and rj[0].get("summary") == "job-7 摘要",
          [(x.get("job_id"), len(x.get("tools") or [])) for x in rj])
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


def main() -> int:
    for fn in (t_storage, t_render_and_inject, t_writer_task, t_schedule,
               t_lifecycle_restart, t_lifecycle_rollback, t_noop_finish,
               t_budget_exhausted_no_publish, t_budget_and_tool_log,
               t_eval_rule_tool_path, t_eval_rule_guardrail,
               t_gc_protects_baseline):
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
