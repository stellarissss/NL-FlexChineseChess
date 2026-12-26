"""Agent 运行时：主理人 + 并行工人 + 构建发布 + 事件流。"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import time
import traceback
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent import prompts
from agent import context_notes
from agent.complexity import (BudgetPolicy, ComplexityEstimate,
                              dup_limit_for_tier, escalate, estimate_complexity,
                              policy_for_tier)
from agent.llm import CLIENT, LLMError
from agent.tools import TOOLS, FastPathState, ToolContext, dispatch, is_fast_path
from agent.validate import (alive_type_counts, check_engine,
                            classify_validation_errors, live_type_mismatch,
                            run_validation)
from agent.workspace import (CORE_ITEMS, Build, create_build, gc, promote,
                             rollback_last)
from core import paths
from core.ai_config import (get_agent_think, get_agent_effort,
                            get_first_turn_think, get_first_turn_effort)
from core.meter import METER

# 全链路思考开关：默认关闭（其余轮 / 工人保持 0.6s 级快答）。
# 设 DEEPSEEK_AGENT_THINK=low|high|max 并重启服务可为整条流水线开思考。
AGENT_THINK = get_agent_think()
AGENT_EFFORT = get_agent_effort()

# 首轮（理解指令）分级思考：默认 low，独立开关，与上面解耦。
# 只作用于主循环 step==0；语义消歧 + 几何后果预演在这一步完成。
FIRST_TURN_THINK = get_first_turn_think()
FIRST_TURN_EFFORT = get_first_turn_effort()

HARD_BUDGET = 360.0          # 玩家指令的硬上限（秒）
RESERVE_FOR_DELIVERY = 22.0  # 留给校验与发布
MAX_ORCH_STEPS = 300         # 步数护栏：历史实测时间预算才是真瓶颈（56 步 ~110s 就耗尽），
                             # 放宽步数、仍由 HARD_BUDGET 兜底，避免「还有时间却没步数」。
                             # 2026-12 QA-LIVE-002 复盘：80 步被撞顶 4 次（C1/C3/N1/N4），
                             # 80 步只花 60–77s（HARD_BUDGET=360s 还有大量余量），
                             # 上调到 150 步让「时间」而不是「步数」成为唯一瓶颈。
                             # 2026-12 QA-LIVE-003 复跑：150 步又被走满（C2 黑白棋 150 步
                             # 99s，时间还剩 ~240s，超时保护 RESERVE_FOR_DELIVERY 没触发）
                             # → 上调到 220 步；时间保护不变（HARD_BUDGET=360 / 留 22s 交付）。
                             # 2026-12 QA-LIVE-005 C2：未发布草稿把 220 步走满只花 189s
                             # （HARD_BUDGET=360s 还剩 ~170s）→ 上调到 300 步；时间保护
                             # （HARD_BUDGET=360 / RESERVE_FOR_DELIVERY=22）保持不变。
MAX_WORKER_STEPS = 12
MAX_WORKERS = 4

# V4.4.6：复杂度动态预算的绝对上限与草稿留存目录（只进 staging，绝不碰 active）。
ABSOLUTE_MAX_BUDGET = 1200.0    # 运行时升档后也不得超过此绝对上限，防挂死
ABSOLUTE_MAX_ORCH_STEPS = 2500  # 主循环遍历上界，实际步数由 self.budget_policy.max_steps 动态判定
STAGING_DIR = paths.RUNTIME_DIR / "staging"
STAGING_KEEP = 2                # 只保留最近 2 份未完草稿
RESUME_HINT_TMPL = (
    "【草稿已继承，可续跑】检测到同一棋种上一次未发布的改造草稿（job={job_id}，"
    "原因：{state}）。本轮新构建已自动继承该草稿的 games/ 与 static/ 资产，"
    "core/agent/main.py 仍来自应用根目录；请直接核对当前 build 现状并继续完成改造，"
    "无需（也无法）访问 staging 目录。若本轮指令与草稿无关或已完成，忽略本提示即可。"
)

# v3：get_rules_section / list_primitives 为纯读工具，可并发；
# compile_rules 会写 ctx.last_compile_ok（门禁态），保持串行，不并入此集合。
# eval_rule 只读（读 game.json + 内存求值，不改任何文件/门禁态），可并发。
READ_ONLY_TOOLS = {"list_files", "read_file", "grep", "get_state",
                   "get_rules_section", "list_primitives", "eval_rule"}

RESULT_FILE = paths.RUNTIME_DIR / "last_job.json"
# last_job.json 里滚动保留最近 N 个 job 的留痕（tools / last_tool_error / state /
# summary / ts）：以前只留最后一个 job，失败 job（如 QA-LIVE-005 C2 耗尽 220 步）
# 随后被下一条指令覆盖，事后查不到「它到底调了什么工具、最后错在哪」。
# ENG-P0-032（V4.1.1）：5 → 8（QA-LIVE-009 建议：KEEP=5 时 C1 的 loop_guard
# 快照会被后续 job 滚掉，事后查不到循环截停证据）。
RECENT_JOBS_KEEP = 8

# ── validate 死结软熔断（纯逻辑，可独立单测） ──
# P1-E：同一校验错误连报 22 次、80 步耗尽。这里只产出「引导文案」由主循环注入
# messages，不拦截 finish、不改 validate 判定，也不碰环境类错误分诊（那部分仍由
# tools.py / _finish 各自处理），保持自由度契约。
VALIDATE_LOOP_THRESHOLD = 20   # V4.4.3：4→20，与主闸同量级；且不再 emit warn（见主循环）


def validate_error_signature(res: Optional[Dict[str, Any]]) -> str:
    """把一次 validate 结果的错误列表规范化成可比较签名；通过/无错误返回 ''。

    - 只取构建类错误：环境/门禁类错误（409 / need_token / 座位…）走既有分诊，
      不参与死结判定，避免把「由人工处理」的错误误判成构建死结。
    - 顺序无关 + 折叠空白：同一组错误的展示顺序或换行变化不影响签名。
    """
    if not res or res.get("ok"):
        return ""
    errs = res.get("errors") or []
    if isinstance(errs, str):
        errs = [errs]
    use: List[Any] = list(errs)
    try:
        env_errs, build_errs = classify_validation_errors(errs)
        if build_errs:
            use = build_errs
        elif env_errs:
            return ""  # 全是环境/门禁类：走既有分诊，不参与死结判定
    except Exception:
        pass
    norm = [" ".join(str(e).split()) for e in use]
    return " || ".join(sorted(x for x in norm if x))


class ValidateLoopBreaker:
    """跟踪连续相同的 validate 错误签名；达到阈值返回引导文案，否则 None。

    纯状态机，不依赖运行时/网络，便于单测。软熔断：只产出文案，绝不硬拦
    finish 或擅自改校验逻辑。
    """

    def __init__(self, threshold: int = VALIDATE_LOOP_THRESHOLD):
        self.threshold = max(1, int(threshold))
        self.signature = ""
        self.streak = 0

    def observe(self, res: Optional[Dict[str, Any]]) -> Optional[str]:
        """喂入一次 validate 结果；连续同签名达阈值时返回引导文案，否则 None。"""
        sig = validate_error_signature(res)
        if not sig:
            self.signature, self.streak = "", 0
            return None
        if sig == self.signature:
            self.streak += 1
        else:
            self.signature, self.streak = sig, 1
        if self.streak >= self.threshold:
            return (f"校验已连续 {self.streak} 次报同一错误，这是死结信号："
                    "立即停止修改当前文件，回退这些无效改动，改用最小改动方案；"
                    "若确属平台校验矛盾（非你的构建缺陷），在 summary 里如实上报，"
                    "禁止再重复同一种修改。")
        return None


# ── eval_rule 自测收敛护栏（ENG-P0-028 / QA-LIVE-008 B1）──────────────
# 事故（QA-LIVE-008 · 12d72d0 回归）：新增的只读求值工具 eval_rule 放出来后，Agent
# 在 compile_rules/validate 已通过后仍连续调用它（C1/C1b 的 job 截尾 200 条工具记录
# 全部是 eval_rule、ok 全 true；C3 也 189 连调），直到时间/步数预算耗尽，从不调
# finish；而正常的 C2/C2b 只用 4–5 次就 finish。工具本身没问题（算得对），缺的是
# 「自测要有上限」的收敛护栏。
# 设计（三层，只作用于 eval_rule，绝不禁用 validate / finish / 编辑类工具 → 不会死锁）：
#   1) 连续软阈值 SOFT_STREAK=50：返回体内追加 notice（提示立刻 validate→finish）；
#   2) 连续硬阈值 HARD_STREAK=200 或 单 job 总配额 TOTAL_QUOTA=240：软禁用 eval_rule
#      —— 直接返回 ok=false 的配额文案、不再实际求值（不再烧 CPU/步数）；
#      任何**非 eval_rule** 工具调用（编辑/patch/compile/validate…）或文件改动都会
#      清零「连续」计数（连续型软禁用随之解除），但「总配额」不重置（单 job 硬顶）；
#   3) 重复阈值 DUP_STREAK=20：同一 (expr+bindings+scope) 连续第 20 次起直接返回
#      {"ok": true, "duplicate": true, ...} 不再求值（同一表达式多算没有新信息）。
# V4.4.3 阈值理由（根治循环误报）：主闸 LOOP_DUP_LIMIT_HIGH=200，子闸原 3/10/40/60
# 远低于主闸且只读工具不清零，正常改造多查几步就被误判「重复/配额耗尽」并 emit warn。
# 现统一抬到主闸同量级（dup20/soft50/hard200/quota240），并且所有循环类 emit 降级为
# info/静默（只留 loop_stats 供复盘）。收敛提示仍随工具返回 JSON 传给 Agent，不影响自收敛。
# V4.4.3 根治「循环误报」：主闸已放宽到 200（LOOP_DUP_LIMIT_HIGH），但本组子闸
# 仍是 3/10/40/60 且只读工具不清零，导致正常改造被反复判重复/配额耗尽并 emit warn
# （用户看到的 ⏳ 循环误报）。现提升到主闸同量级；循环类 emit 全部降级为 info/静默，
# 收敛提示仍随工具返回 JSON 传给 Agent（不影响自收敛），仅从用户步骤流里消失。
EVAL_RULE_SOFT_STREAK = 50
EVAL_RULE_HARD_STREAK = 200
# quota 必须 > hard：否则「连续硬闸」触发时 total 已到顶，编辑后无法再自测（破坏
# lift-by-edit 恢复机制）。留 40 余量给「改一轮→再自测」，仍远高于正常 4–5 次。
EVAL_RULE_TOTAL_QUOTA = 240
EVAL_RULE_DUP_STREAK = 20

EVAL_RULE_QUOTA_MSG = ("eval_rule 自测配额已用尽（连续自测未推进规则）。"
                       "请立即 validate() 并 finish()；不要再调用 eval_rule。")
EVAL_RULE_DUP_MSG = "同一表达式已求值多次，结果同上；请推进到 validate/finish"


def eval_rule_key(args: Optional[Dict[str, Any]]) -> str:
    """规范化 eval_rule 的调用身份：expr + bindings + scope（键序无关 JSON）。"""
    a = args if isinstance(args, dict) else {}
    try:
        return json.dumps(
            {"expr": a.get("expr"), "bindings": a.get("bindings") or {},
             "scope": str(a.get("scope") or "opening").strip().lower()},
            sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return repr(a)[:400]


class EvalRuleGovernor:
    """eval_rule 的收敛护栏：连续计数 / 单 job 总配额 / 重复检测。纯状态机，可单测。

    用法（必须 before → dispatch → after 成对）：
      · before(args)：在实际求值**之前**调用；返回非 None 表示已被拦下（该字符串
        直接作为工具结果，不再 dispatch）。可能是配额耗尽（ok=false，软禁用）或
        重复（ok=true, duplicate=true）。
      · after(args, result)：求值返回后调用；推进/缓存并在达到软阈值时把 notice
        塞进返回 JSON（模型看工具结果就知道该收敛）。
      · observe_other(name, writes)：任何非 eval_rule 工具调用 / 文件写入后调用，
        清零连续与重复计数（单 job 总配额 total 不重置）。
    """

    NOTICE_TEXT = ("已连续自测 {n} 次且规则未改（eval_rule 单 job 累计 {total}/{quota}）："
                   "自测只需少量关键抽查，请立即 validate() → finish()；不要逐格穷举。")

    def __init__(self, soft: int = EVAL_RULE_SOFT_STREAK, hard: int = EVAL_RULE_HARD_STREAK,
                 quota: int = EVAL_RULE_TOTAL_QUOTA, dup: int = EVAL_RULE_DUP_STREAK):
        self.soft = max(1, int(soft))
        self.hard = max(1, int(hard))
        self.quota = max(1, int(quota))
        self.dup = max(2, int(dup))
        self.reset()

    def reset(self):
        self.streak = 0            # 连续 eval_rule 次数（非 eval 调用 / 文件改动清零）
        self.total = 0             # 单 job eval_rule 总调用（实际求值的），不随清零
        self.dup_streak = 0        # 同一 key 连续重复次数
        self.last_key = ""
        self.last_notice = ""      # 最近一次 after() 注入的 notice（供 emit）
        self.last_block = ""       # 最近一次 before() 拦截原因："quota" / "duplicate" / ""
        self.blocked_calls = 0     # 被护栏拦下（未实际求值）的次数
        self.duplicate_calls = 0   # 重复拦截次数
        self._cached_key = ""
        self._cached_value: Any = None
        self._last_writes: Any = None

    def quota_exhausted(self) -> bool:
        """连续硬阈值或单 job 总配额到顶 → eval_rule 软禁用。"""
        return self.streak >= self.hard or self.total >= self.quota

    def before(self, args: Optional[Dict[str, Any]]) -> Optional[str]:
        """求值前调用。返回非 None = 拦下（直接用该 JSON 作工具结果，不再求值）。"""
        self.last_block = ""
        key = eval_rule_key(args)
        if self.quota_exhausted():
            self.last_block = "quota"
            self.blocked_calls += 1
            return json.dumps({
                "ok": False, "error": EVAL_RULE_QUOTA_MSG, "blocked": True,
                "streak": self.streak, "total": self.total,
                "hint": "直接 validate() 检查、再 finish() 发布；要改规则先用 patch_rules/write_file"
                        f"（改完连续计数清零，但单 job 总配额 {self.quota} 次不重置）。",
            }, ensure_ascii=False)
        self.streak += 1
        self.total += 1
        if key == self.last_key:
            self.dup_streak += 1
        else:
            self.last_key = key
            self.dup_streak = 1
        if self.dup_streak >= self.dup:
            self.last_block = "duplicate"
            self.duplicate_calls += 1
            payload: Dict[str, Any] = {
                "ok": True, "duplicate": True, "notice": EVAL_RULE_DUP_MSG,
                "streak": self.streak, "total": self.total,
            }
            if self._cached_key == key and self._cached_value is not None:
                payload["value"] = self._cached_value
            return json.dumps(payload, ensure_ascii=False, default=str)
        return None

    def after(self, args: Optional[Dict[str, Any]], result: Any) -> Any:
        """求值后调用：缓存结果；连续次数 ≥ soft 时在返回 JSON 里追加 notice。"""
        self.last_notice = ""
        payload = None
        if isinstance(result, str):
            try:
                payload = json.loads(result)
            except Exception:
                payload = None
        if isinstance(payload, dict):
            self._cached_key = eval_rule_key(args)
            if payload.get("ok") and "value" in payload:
                self._cached_value = payload.get("value")
        if self.streak >= self.soft:
            self.last_notice = self.NOTICE_TEXT.format(
                n=self.streak, total=self.total, quota=self.quota)
            if isinstance(payload, dict):
                payload["notice"] = self.last_notice
                payload["streak"] = self.streak
                payload["eval_rule_total"] = self.total
                return json.dumps(payload, ensure_ascii=False, default=str)
            return str(result) + " " + self.last_notice
        return result

    def observe_other(self, name: str = "", writes: Any = None) -> None:
        """非 eval_rule 工具调用（或任意文件写入）后调用：清零连续/重复计数。

        连续计数只反映「没有推进动作的裸自测」；一旦有编辑 / patch / compile /
        validate 等推进动作，或 ctx.writes 变化（任何文件改动），连续计数即清零。
        单 job 总配额（total）**不**清零。

        ENG-P0-030 收紧：**只读工具（READ_ONLY_TOOLS）不再清零** eval 连续计数。
        旧实现对「任何非 eval_rule 调用」都清零 → 模型只要在自测中间插一次
        read_file/get_state，self-check streak 就被洗回 0，软/硬阈值永远到不了
        （护栏可被绕过）。现在只有**推进类**调用才清零（总配额仍不清零）。
        """
        if name in READ_ONLY_TOOLS:
            return
        self.streak = 0
        self.dup_streak = 0
        self.last_key = ""
        self._cached_key = ""
        self._cached_value = None
        if writes is not None:
            self._last_writes = writes


# ── V4.3.0 反循环：极高位「完全重复调用」精确闸（契约 §4.4）──────────────
# 旧版 V4.1/V4.1.1 的 stale（40/56）、no-tool（3）、只读软/硬（24/50）、
# 短阈值重复失败（3）等截停逻辑在 12-17 的房间一测试里把三次认真改造全部误杀，
# 用户拍板全部取消。V4.3.0 只保留**一道**硬闸：
#   · key = loop_call_key(name, args)（工具名 + 键序无关 JSON 参数）；
#   · 同一 key **连续**调用达 LOOP_DUP_LIMIT_HIGH=200 才 abort（真卡死才触发）；
#   · 同 key 第 4 次起返回缓存结果 + notice（省 token），**不 abort、不阻断写工具**；
#   · 任何不同参数（=不同 key）、任何写工具调用、编译成功即清零计数；
#   · 只读大结果可缓存短路，这是本轮保留的唯一「省额度」价值。
# 目标：认真细改（不同参数、多次编辑、多次读取）永不误杀。
LOOP_DUP_LIMIT_HIGH = 200
LOOP_DUP_NOTICE_FROM = 4
LOOP_CACHE_MAX_ENTRIES = 100         # dup 结果缓存：最多 100 条
LOOP_CACHE_MAX_BYTES = 32 * 1024     # 单条 ≤32KB（更大的结果不缓存）
LOOP_CACHE_MAX_TOTAL = 256 * 1024    # 缓存总字节上限，FIFO 淘汰最旧
LOOP_KEYS_MAX = 500                  # 计数表上限（超出丢最旧，宁可漏判不误判）
LOOP_ABORT_DUP_MSG = ("同一调用（同工具 + 同参数）连续重复 {n} 次，判定为卡死循环，"
                      "已自动截停；本轮改动未发布，当前版本保持不变")
LOOP_ABORT_DEFAULT_MSG = "检测到完全重复调用循环，已自动截停（本轮未发布）"

# 兼容性常量：保留符号，供旧调用方/可观测脚本 import 不炸；语义已停用（不再触发截停）。
LOOP_READONLY_SOFT = 0
LOOP_READONLY_HARD = 0
LOOP_DUP_LIMIT = LOOP_DUP_NOTICE_FROM
LOOP_ABORT_AFTER_BLOCKS = 0
LOOP_NO_TOOL_LIMIT = 0
LOOP_FAIL_REPEAT = 0
LOOP_STALE_SOFT = 0
LOOP_STALE_ABORT = 0
LOOP_CHECK_TOOLS = {"compile_rules", "validate", "finish", "spawn_workers"}


def loop_dup_notice(n: int) -> str:
    """V4.4.1：按同参重复次数 n 动态升级的强提示（阈值/截停逻辑一律不动）。

    三档：4-9 温和提醒结果不变 → 10-49 明确要求换动作 → ≥50 强硬禁止同参再调用。
    文案只促进行动，绝不给「继续重试也无妨」的暗示；不 abort、不阻断写工具，
    写工具 / 不同参数 / 编译成功仍照旧清零（自由度契约不变）。
    """
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = LOOP_DUP_NOTICE_FROM
    if n >= 50:
        return (f"禁止再次以相同参数调用此工具：该调用本轮已重复 {n} 次，结果始终不变；"
                "继续重复将被判定为卡死循环并终止本轮（本轮改动不予发布）。"
                "现在就换工具 / 换参数 / compile_rules / finish，不要重复读取同一结果。")
    if n >= 10:
        return (f"该调用已重复 {n} 次且结果不变，继续重试不会得到不同结果。"
                "立即停止重复探测：换参数、做一次编辑 / 编译，或直接 finish 推进。")
    return (f"同一调用本轮已重复 {n} 次，结果与之前完全相同。"
            "请换参数或做一次编辑 / 编译推进，不要继续以相同参数重复调用。")


def loop_call_key(name: str, args: Optional[Dict[str, Any]] = None) -> str:
    """调用的规范化身份：工具名 + 键序无关 JSON 参数（不同参数不会误判重复）。"""
    a = args if isinstance(args, dict) else {}
    try:
        return f"{name}|" + json.dumps(a, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return f"{name}|" + repr(a)[:400]


class LoopGuard:
    """V4.3.0 反循环精确闸（纯状态机：同步、无 await，适配并发只读 gather）。

    API 与旧版保持同构，主循环/工人/_guarded_dispatch 无需大改：
      · before(name, args) -> Optional[str]：非 None = 拦下（重复缓存 / 200 次 abort）；
        写工具与检查工具永不返回非 None（不阻断）；
      · after(name, args, result) -> Any：只读调用后缓存第一次结果；
      · after_tool(name, args, result) / on_progress / note_check：不同的清零时机；
      · note_no_tool / note_step：保留为 no-op（V4.3.0 不再因空转/步级只读截停）；
      · should_abort() / abort_check() / abort_reason：唯一 aborted 来源（≥200 次同 key）。

    snapshot 保留旧可观测字段（下游 last_job.json / 前端展示不炸），并新增契约 §4.3
    的三个技能字段：skills_index_lines / skills_total / evolve_last_op。
    """

    def __init__(self, dup_limit_high: int = LOOP_DUP_LIMIT_HIGH):
        self.dup_limit_high = max(2, int(dup_limit_high))
        self.reset()

    def reset(self):
        self.aborted = False
        self.abort_reason = ""
        self._counts: "OrderedDict[str, int]" = OrderedDict()
        self._cache: "OrderedDict[str, str]" = OrderedDict()
        self._cache_bytes = 0
        self.total_calls = 0
        self.dup_blocked = 0          # 命中「缓存 + notice」短路的次数（非 abort）
        self.dup_streak_max = 0       # 本 job 同一 key 连续调用峰值
        self.current_key = ""
        # V4.4.6 进展感知：自上次实质进展以来「无进展」的只读重复次数。
        # 实质进展（写成功/编译成功/换参数只读/新表达式求值/spawn 成功）清零并递增 epoch。
        self.no_progress_streak = 0
        self.progress_epoch = 0
        self._last_ro_key = ""
        # 下面字段只用于可观测兼容，不再参与任何截停判定（保持旧快照结构）。
        self.readonly_streak = 0
        self.readonly_max_streak = 0
        self.readonly_total = 0
        self.hard_blocked = 0
        self.soft_notices = 0
        self.blocked_steps = 0
        self.no_tool_streak = 0
        self.epoch = 0
        self.repeat_blocked = 0
        self.stale_calls = 0
        self.stale_aborted = False
        self.last_action = ""
        self.last_notice = ""
        self.last_warn = False
        self.soft = 0
        self.hard = 0
        self.fail_repeat = 0

    # ── 状态查询 ──
    def should_abort(self) -> bool:
        return bool(self.aborted)

    def abort_check(self) -> bool:
        return self.should_abort()

    def hard_active(self) -> bool:
        """V4.3.0 停用硬软禁用，恒 False（旧调用方兼容）。"""
        return False

    def take_stale_notice(self) -> str:
        """V4.3.0 停用 stale 空转提示，恒空（旧调用方兼容）。"""
        return ""

    # ── 计数清零（不同参数 / 写工具 / 编译成功）──
    def _clear_counts(self, clear_cache: bool = True) -> None:
        """清零重复计数；默认同时失效只读结果缓存（写后不得再读旧值）。"""
        self._counts.clear()
        if clear_cache:
            self._cache.clear()
            self._cache_bytes = 0
        self.current_key = ""
        self.readonly_streak = 0
        self._last_ro_key = ""

    def _dup_payload(self, key: str, n: int) -> str:
        cached = self._cache.get(key)
        notice = loop_dup_notice(n)
        if cached is None:
            return json.dumps({
                "ok": True, "duplicate": True, "loop_guard": True,
                "notice": notice, "repeat": n,
                "hint": "缓存已淘汰或结果过大；立即用已有信息推进（换参数 / 编辑 / 编译 / finish），"
                        "不要以相同参数重复调用。",
            }, ensure_ascii=False)
        try:
            payload = json.loads(cached)
        except Exception:
            payload = None
        if isinstance(payload, dict):
            payload = dict(payload)
            payload["duplicate"] = True
            payload["loop_guard"] = True
            payload["notice"] = notice
            return json.dumps(payload, ensure_ascii=False, default=str)
        return json.dumps({
            "ok": True, "duplicate": True, "loop_guard": True,
            "notice": notice, "result": cached,
        }, ensure_ascii=False)

    def _abort_payload(self, n: int) -> str:
        return json.dumps({
            "ok": False, "blocked": True, "loop_guard": True,
            "error": self.abort_reason, "repeat": n,
            "dup_limit_high": self.dup_limit_high,
        }, ensure_ascii=False)

    def _remember(self, name: str, args: Optional[Dict[str, Any]], result: Any) -> None:
        """缓存第一次的只读结果（供第 4 次起短路复用）；过大不缓存。"""
        if not isinstance(result, str) or len(result) > LOOP_CACHE_MAX_BYTES:
            return
        key = loop_call_key(name, args)
        if key in self._cache:
            return
        self._cache[key] = result
        self._cache_bytes += len(result)
        while self._cache and (len(self._cache) > LOOP_CACHE_MAX_ENTRIES
                               or self._cache_bytes > LOOP_CACHE_MAX_TOTAL):
            _, old = self._cache.popitem(last=False)
            self._cache_bytes -= len(old)

    # ── 拦截 / 记录 ──
    def before(self, name: str, args: Optional[Dict[str, Any]] = None,
               cache_shortcut: bool = True) -> Optional[str]:
        """所有工具调用前调用。只读完全重复才可能返回非 None（缓存 / 进展感知硬闸）。

        V4.4.6 进展感知：
          · 不同参数的只读调用视为实质进展 → on_progress(clear_cache=False)，
            清零 no_progress_streak、递增 progress_epoch；
          · 同 key 只读重复且自上次实质进展以来无进展 → no_progress_streak += 1；
          · 硬闸 = 同 key 连续重复且 no_progress_streak ≥ dup_limit_high
            （默认 200，复杂任务按档放宽到 240/320/400）：真卡死照拦，
            每轮有写入/编译/换参数的复杂任务不误拦；
          · cache_shortcut=False（eval_rule 专属）：只保留进展计数与硬闸兜底，
            不做第 4 次缓存短路，以免屏蔽 EvalRuleGovernor 的配额判定。
        """
        self.last_action = ""
        key = loop_call_key(name, args)
        self.current_key = key
        self.total_calls += 1
        # 写工具 / 检查工具：不短路、不阻断（自由度契约）。写工具调用即清零；
        # 检查工具交给 after_tool 按成败决定（编译成功清零）。
        if name not in READ_ONLY_TOOLS:
            if name not in LOOP_CHECK_TOOLS:
                self._clear_counts()
            return None
        # 不同参数只读 = 新信息 = 实质进展（不清缓存：纯读换参不构成写后失效）
        # 注意顺序：on_progress 会重置 _last_ro_key，必须先归零再记本轮新 key。
        if key != self._last_ro_key:
            self.on_progress(clear_cache=False)
            self._last_ro_key = key
        n = self._counts.get(key, 0) + 1
        self._counts[key] = n
        while len(self._counts) > LOOP_KEYS_MAX:
            self._counts.popitem(last=False)
        self.readonly_streak = n
        self.readonly_total += 1
        if n > self.readonly_max_streak:
            self.readonly_max_streak = n
        if n > self.dup_streak_max:
            self.dup_streak_max = n
        # 同 key 重复且自上次实质进展以来无新信息 → 累加无进展计数
        self.no_progress_streak = n if n == 1 else self.no_progress_streak + 1
        # 唯一硬闸：同 key 连续重复且无实质进展达阈值（默认 200）
        if n >= self.dup_limit_high and self.no_progress_streak >= self.dup_limit_high:
            self.aborted = True
            self.abort_reason = LOOP_ABORT_DUP_MSG.format(n=n)
            self.last_action = "abort"
            return self._abort_payload(n)
        # 第 4 次起：缓存短路，省 token，但不 abort、不阻断（eval_rule 关闭此短路）
        if cache_shortcut and n >= LOOP_DUP_NOTICE_FROM:
            self.dup_blocked += 1
            self.last_action = "dup"
            return self._dup_payload(key, n)
        return None

    def after(self, name: str, args: Optional[Dict[str, Any]] = None,
              result: Any = "") -> Any:
        """只读调用（已 dispatch）后调用：仅缓存第一次结果，不再附加任何 soft notice。"""
        self.last_notice = ""
        self.last_warn = False
        if name in READ_ONLY_TOOLS:
            self._remember(name, args, result)
        return result

    def note_check(self, name: str = "") -> None:
        """检查类工具调用后：清零重复计数（编译成功在 after_tool 再确认一次）。"""
        self._clear_counts()
        self.blocked_steps = 0
        self.no_tool_streak = 0
        self.epoch += 1
        self.last_action = ""

    def on_progress(self, name: str = "", clear_cache: bool = True) -> None:
        """成功推进后：清零计数与无进展连击、递增 progress_epoch。

        写工具 / 编译成功默认 clear_cache=True（写后只读缓存立即失效）；
        不同参数的纯读调用传 clear_cache=False（仅记进展，不清缓存）。
        """
        self._clear_counts(clear_cache=clear_cache)
        self.blocked_steps = 0
        self.no_tool_streak = 0
        self.no_progress_streak = 0
        self.progress_epoch += 1
        self.epoch += 1
        self.last_action = ""
        self.last_notice = ""

    def after_tool(self, name: str, args: Optional[Dict[str, Any]],
                   result: Any = "") -> None:
        """非只读工具 dispatch 后：成功即清零（含编译成功）；失败不清（自由度优先）。"""
        r = result if isinstance(result, str) else str(result)
        failed = r.startswith("ERROR") or r.startswith("FAILED")
        if failed:
            return
        self._fail_sig_clear = getattr(self, "_fail_sig_clear", 0) + 1
        self.on_progress(name)

    def note_no_tool(self, validation_ok: bool = False) -> bool:
        """V4.3.0 停用 no-tool 截停：只记数，恒不中止（保留旧语义的调用点）。"""
        self.no_tool_streak = 0 if validation_ok else self.no_tool_streak + 1
        return False

    def note_step(self, all_readonly: bool = False, progressed: Optional[bool] = None) -> int:
        """V4.3.0 停用步级只读截停：no-op（保留旧调用点）。"""
        return 0

    def snapshot(self) -> Dict[str, Any]:
        """可观测快照：旧字段全保留（last_job.json / 前端展示不炸）+ 三技能字段。"""
        try:
            from agent import skills as _skills
            idx_lines = _skills.skills_index_lines()
            total = _skills.skill_count()
            last_op = _skills.last_evolve_op()
        except Exception:
            idx_lines, total, last_op = 0, 0, ""
        return {
            "readonly_streak": self.readonly_streak,
            "readonly_max_streak": self.readonly_max_streak,
            "readonly_total": self.readonly_total,
            "dup_blocked": self.dup_blocked,
            "hard_blocked": self.hard_blocked,
            "soft_notices": self.soft_notices,
            "blocked_steps": self.blocked_steps,
            "aborted": self.aborted,
            "abort_reason": self.abort_reason,
            "no_tool_streak": self.no_tool_streak,
            "epoch": self.epoch,
            "repeat_blocked": self.repeat_blocked,
            "stale_calls": self.stale_calls,
            "stale_aborted": self.stale_aborted,
            # 契约 §4.3：自进化可观测字段
            "skills_index_lines": idx_lines,
            "skills_total": total,
            "evolve_last_op": last_op,
            # V4.3.0 精确闸自身状态
            "loop_dup_limit_high": self.dup_limit_high,
            "dup_streak_max": self.dup_streak_max,
            # V4.4.6 进展感知状态（旧字段全保留，新增两字段向后兼容）
            "no_progress_streak": self.no_progress_streak,
            "progress_epoch": self.progress_epoch,
        }

class PublishError(RuntimeError):
    """发布后自检不通过 —— 已自动回滚，需要 Agent 继续修。"""


# ── V4.4.6 草稿留存可续跑（staging 与 active 完全隔离）──
def save_staging_draft(build_root: Path, *, job_id: str, game_id: str,
                       command: str, state: str, error: str = "",
                       staging_dir: Optional[Path] = None) -> Optional[Path]:
    """把未发布 build 复制到 staging/<job_id>/ 并写 meta.json；只留最近 STAGING_KEEP 份。

    纯文件操作，绝不调用 promote / write_active，线上 active 不受任何影响。
    staging_dir 可注入以便单测隔离。
    """
    base = staging_dir if staging_dir is not None else STAGING_DIR
    try:
        base.mkdir(parents=True, exist_ok=True)
        dst = base / str(job_id)
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(build_root, dst, ignore=shutil.ignore_patterns(
            "__pycache__", "*.pyc", "runtime", ".git"))
        meta = {"job_id": str(job_id), "command": command, "game_id": game_id,
                "state": state, "error": error, "ts": time.time()}
        (dst / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        dirs = sorted((p for p in base.iterdir()
                       if p.is_dir() and (p / "meta.json").is_file()),
                      key=lambda p: (p / "meta.json").stat().st_mtime, reverse=True)
        for old in dirs[STAGING_KEEP:]:
            shutil.rmtree(old, ignore_errors=True)
        return dst
    except Exception:
        return None


def find_resume_draft(game_id: str,
                      staging_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """查同 game_id 最近一份未完草稿 meta；无则返回 None。"""
    base = staging_dir if staging_dir is not None else STAGING_DIR
    if not base.is_dir():
        return None
    cands: List[Dict[str, Any]] = []
    try:
        for p in base.iterdir():
            if not p.is_dir():
                continue
            try:
                meta = json.loads((p / "meta.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(meta, dict):
                continue
            if game_id and meta.get("game_id") != game_id:
                continue
            if meta.get("state") == "done":
                continue
            # 带上草稿目录路径（str）供 _run 起点选择与提示词使用；其余 meta 字段不变。
            cands.append({**meta, "path": str(p)})
    except Exception:
        return None
    if not cands:
        return None
    cands.sort(key=lambda m: float(m.get("ts") or 0), reverse=True)
    return cands[0]


def clear_resume_draft(job_id: str, staging_dir: Optional[Path] = None) -> None:
    """成功 finish 后清理已续跑的 staging 目录。"""
    base = staging_dir if staging_dir is not None else STAGING_DIR
    if not job_id:
        return
    dst = base / str(job_id)
    if dst.is_dir():
        shutil.rmtree(dst, ignore_errors=True)


def _current_game_json(session) -> Dict[str, Any]:
    """读取当前 active 构建的 game.json 结构信号（失败退化为空 dict）。"""
    try:
        p = Path(session.build_dir) / "games" / str(session.game_id) / "game.json"
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


class AgentRuntime:
    def __init__(self):
        self.state: str = "idle"          # idle|running|done|error|cancelled
        self.job_id: str = ""
        self.events: List[Dict[str, Any]] = []
        self._seq = 0
        self.command: str = ""
        self.started_at: float = 0.0
        self.finished_at: float = 0.0
        self.summary: str = ""
        self.error: str = ""
        self.phase: str = ""
        self.validation: Dict[str, Any] = {}
        self.build: Optional[Build] = None
        self.game_id: str = "xiangqi"
        self.task: Optional[asyncio.Task] = None
        self.logs: List[Dict[str, Any]] = []
        self.steps: int = 0
        self.deadline: float = 0.0
        # QA-LIVE-003 诊断诉求：任务记录里留住「工具调用序列 + 最后一次工具错误」，
        # 这样事后只看 last_job.json 就能复盘（原先进程内 events 只留尾部、重启即丢）。
        self.tool_log: List[Dict[str, Any]] = []
        self.last_tool_error: str = ""
        # V4.4.3 P1：本 job 内 eval_rule 报出但尚未修复的语义致命错误（编译门禁
        # 抓不到 eval_rule 运行时错误，这是「完成≠正确」的漏洞）。修复后重新求值
        # 成功即清除；finish 前若仍非空则拒绝发布。
        self.unresolved_semantic: str = ""
        # ENG-P0-026（QA-LIVE-007 P2 可观测性）：每次 validate / compile 的摘要
        # {ts, tool, ok, errors[≤3 截断], warnings[≤2]}，只留最近 VALIDATIONS_KEEP 条。
        # 事后只看 last_job.json 就能确认「哪条硬错误拦住了 Agent」（如
        # place_moves_errors 是否命中、开局无动作/首手终局是否触发）。
        self.validations: List[Dict[str, Any]] = []
        # D2/D3：本次发布的客观变更清单（按 id 的 type/name 等字段变化 + 规则配置）。
        # 只用于告警与展示，绝不参与回滚/中断判定。
        self.objective_diff: List[Dict[str, Any]] = []
        # ENG-P0-028（QA-LIVE-008 B1）：eval_rule 自测收敛护栏（每 job 重置）。
        self._eval_guard = EvalRuleGovernor()
        # ENG-P0-030（V4.1 反调用循环）：跨全部只读工具的循环护栏（每 job 独立重建）。
        self._loop_guard = LoopGuard()
        self.loop_stats: Dict[str, Any] = {}   # persist 时的 guard 快照（可观测性）
        # V4.4.6：复杂度量化结果与动态预算策略（小改默认保持既有基线）
        self.estimate: ComplexityEstimate = ComplexityEstimate(
            tier="small", score=0, signals=[], budget=policy_for_tier("small"))
        self.budget_policy: BudgetPolicy = policy_for_tier("small")
        self.resume_hint: Optional[Dict[str, Any]] = None
        self._resumed_job_id: str = ""

    # ── 事件 ──
    def emit(self, kind: str, text: str, detail: str = ""):
        self._seq += 1
        ev = {"seq": self._seq, "ts": time.time(), "kind": kind, "text": text, "detail": detail}
        self.events.append(ev)
        if len(self.events) > 800:
            self.events = self.events[-500:]
        self.phase = text
        self.logs.append(ev)
        if len(self.logs) > 400:
            self.logs = self.logs[-300:]
        print(f"[agent] {kind}: {text}", flush=True)

    def status(self, since: int = 0) -> Dict[str, Any]:
        now = time.time()
        elapsed = (now - self.started_at) if self.started_at else 0
        remaining = (max(0, self.budget_policy.hard_budget - elapsed)
                     if self.state == "running" else 0)
        d = {
            "state": self.state,
            "job_id": self.job_id,
            "phase": self.phase,
            "elapsed": round(elapsed, 1),
            "remaining": round(remaining, 1),
            "steps": self.steps,
            "summary": self.summary,
            "error": self.error,
            "finished_at": self.finished_at,
            "validation": self.validation,
            "objective_diff": self.objective_diff,
            "game": self.game_id,
            "events": [e for e in self.events if e["seq"] > since],
            "token": METER.snapshot(),
        }
        return d

    def recent_logs(self, count: int = 20) -> List[Dict[str, Any]]:
        return self.logs[-count:]

    def clear_logs(self):
        self.logs.clear()

    # ── 工具调用留痕（只用于事后诊断，不参与任何判定）──
    TOOL_ARG_MAX = 80            # 其它工具的参数摘要上限（既有口径）
    TOOL_VALUE_MAX = 40          # patch_rules value 摘要上限（V4.1.1）
    EVAL_RULE_ARG_MAX = 160      # eval_rule 参数摘要（expr+bindings+scope）上限
    EVAL_RULE_RESULT_MAX = 120   # eval_rule 结果摘要（ok/value 或 error）上限

    @classmethod
    def _tool_note(cls, name: str, args: Any) -> str:
        """普通工具的 tool_log.a 摘要（V4.1.1：写类工具留 path/value 便于复盘）。

        QA-LIVE-009 P2：C2 的 151 次 patch_rules 在 tools[].a 里全是空串、
        C2b 的 194 次 edit/read 只看得到路径，事后说不清它在改哪个 def。现在：
          · patch_rules → `patch_rules path=<点分路径> value=<摘要>`（各自截断）；
          · edit_file / write_file → `<tool> path=<路径>`；
          · 其它工具保持既有 _snippet 口径（goal/path/name 截 120）。
        全部再按 TOOL_ARG_MAX 截断。
        """
        a = args if isinstance(args, dict) else {}
        if name == "patch_rules":
            path = str(a.get("path") or "").strip()
            bits = [f"patch_rules path={path}"]
            if "value" in a:
                try:
                    vtxt = json.dumps(a.get("value"), ensure_ascii=False,
                                      default=str, sort_keys=True)
                except Exception:
                    vtxt = str(a.get("value"))
                if len(vtxt) > cls.TOOL_VALUE_MAX:
                    vtxt = vtxt[:cls.TOOL_VALUE_MAX] + "…"
                bits.append(f"value={vtxt}")
            return (" ".join(bits))[:cls.TOOL_ARG_MAX]
        if name in ("edit_file", "write_file"):
            return f"{name} path={str(a.get('path') or '')}"[:cls.TOOL_ARG_MAX]
        return cls._snippet({"name": name, "args": a})[:cls.TOOL_ARG_MAX]

    @classmethod
    def _eval_rule_note(cls, args: Any, result: str) -> str:
        """eval_rule 的 tool_log.a = 参数摘要（≤160）+ 结果摘要（≤120）（ENG-P0-028 B7）。

        QA-LIVE-008 B7：旧实现 a 只截 goal/path/name → eval_rule 的 a 恒为空串，
        事后说不清它反复在算哪些表达式。这里同时记「算了什么（expr+bindings+scope）」
        与「算出什么 / 报什么错（ok、value 或 error）」，并做长度截断，避免 tools[]
        （最多 200 条）把 last_job.json / recent_jobs 撑大。
        """
        a = args if isinstance(args, dict) else {}
        try:
            atext_obj: Dict[str, Any] = {
                "expr": a.get("expr"), "bindings": a.get("bindings") or {},
                "scope": str(a.get("scope") or "opening").strip().lower(),
            }
            # ENG-P0-034（V4.1.2）：真走一步的 apply_action 也要进留痕（同样截断）
            if a.get("apply_action") is not None:
                atext_obj["apply_action"] = a.get("apply_action")
            atext = json.dumps(atext_obj, ensure_ascii=False, default=str, sort_keys=True)
        except Exception:
            atext = str(a)
        rsum = ""
        try:
            p = json.loads(result)
        except Exception:
            p = None
        if isinstance(p, dict):
            if p.get("ok"):
                if p.get("duplicate"):
                    rsum = "ok=true duplicate"
                elif p.get("truncated"):
                    rsum = f"ok=true truncated value_chars={p.get('value_chars')}"
                elif "value" in p:
                    rsum = "ok=true value=" + json.dumps(
                        p.get("value"), ensure_ascii=False, default=str)
                else:
                    # 只返回结算信息（apply_action 且没给 expr）
                    st = p.get("status") if isinstance(p.get("status"), dict) else {}
                    rsum = (f"ok=true applied={p.get('applied')} status={st.get('state')}"
                            f"/{st.get('winner')}")
            else:
                rsum = "ok=false " + str(p.get("error") or "")
        else:
            rsum = str(result or "")
        if len(atext) > cls.EVAL_RULE_ARG_MAX:
            atext = atext[:cls.EVAL_RULE_ARG_MAX] + "…"
        if len(rsum) > cls.EVAL_RULE_RESULT_MAX:
            rsum = rsum[:cls.EVAL_RULE_RESULT_MAX] + "…"
        return f"{atext} → {rsum}"

    def _note_tool(self, name: str, args: Any, result: Any, who: str = "") -> None:
        try:
            r = result if isinstance(result, str) else str(result)
            ok = not (r.startswith("ERROR") or r.startswith("FAILED"))
            if name == "eval_rule":
                try:
                    j = json.loads(r)
                    if isinstance(j, dict) and j.get("ok") is False:
                        ok = False      # 求值失败 / 被护栏拦下（配额耗尽）
                except Exception:
                    pass
            else:
                # 被 LoopGuard 拦下（只读 hard 软禁用 / dup 短路 / V4.1.1 重复失败短路）
                # 留痕 ok=false，事后只看 tool_log 就能数出「被护栏拦了多少次」。
                try:
                    j = json.loads(r)
                    if isinstance(j, dict) and (j.get("blocked") is True
                                                or j.get("duplicate") is True):
                        ok = False
                except Exception:
                    pass
            lbl = (who + ":" + name) if who else name
            if name == "eval_rule":
                a = self._eval_rule_note(args or {}, r)
            else:
                a = self._tool_note(name, args or {})
            self.tool_log.append({
                "n": lbl, "ok": ok,
                "a": a,
            })
            if len(self.tool_log) > 400:
                self.tool_log = self.tool_log[-250:]
            if not ok:
                self.last_tool_error = f"{lbl}: {r[:240]}"
            self._track_semantic_error(name, r)
        except Exception:
            pass

    # V4.4.4 P1：eval_rule 运行时才暴露的语义致命错误码（编译门禁抓不到）。
    # 第三类 E_COMBINATION_INVALID：运行时实参个数不匹配，编译门禁抓不到，与超级兵案例同类。
    SEMANTIC_FATAL_CODES = ("E_REF_UNRESOLVED", "E_PRIMITIVE_UNKNOWN",
                            "E_COMBINATION_INVALID")

    def _track_semantic_error(self, name: str, result: str) -> None:
        """追踪 eval_rule 的语义致命错误：报出即置位，真正重求值成功才清除。

        - 只在 eval_rule 上流转；编译成功/只读工具不清除（编译抓不到运行时引用错）。
        - duplicate 短路（ok=true 但 duplicate=true）不算「重新验证成功」，不清除。
        - finish 前若 unresolved_semantic 非空 → 拒绝发布，堵「完成≠正确」。
        """
        if name != "eval_rule":
            return
        try:
            j = json.loads(result)
        except Exception:
            return
        if not isinstance(j, dict):
            return
        err = str(j.get("error") or "")
        if any(code in err for code in self.SEMANTIC_FATAL_CODES):
            self.unresolved_semantic = err[:300]
            return
        # 真正成功求值（非 duplicate 短路且有结果）→ 视为该错误已修复。
        if j.get("ok") is True and not j.get("duplicate") and (
                "value" in j or j.get("applied") is not None):
            self.unresolved_semantic = ""

    # ── validate / compile 摘要留痕（ENG-P0-026 P2 可观测性）──
    VALIDATIONS_KEEP = 8          # 只保留最近 N 条
    VALIDATION_TEXT_MAX = 300     # 单条错误/告警截断长度（别塞全文）

    def _note_validation(self, tool: str, ok: bool, errors: Any = None,
                         warnings: Any = None) -> None:
        """记录一次 validate/compile 的简短摘要：{ts, tool, ok, errors[≤3], warnings[≤2]}。

        纯留痕，不参与任何判定；旧字段（tools/last_tool_error/validation）保持不变。
        """
        def _brief(items: Any, limit: int) -> List[str]:
            if items is None:
                return []
            if isinstance(items, (str, bytes)):
                items = [items]
            elif not isinstance(items, (list, tuple)):
                items = [items]
            out: List[str] = []
            for x in list(items)[:limit]:
                s = str(x)
                out.append(s[:self.VALIDATION_TEXT_MAX]
                           + ("…" if len(s) > self.VALIDATION_TEXT_MAX else ""))
            return out
        try:
            rec = {"ts": round(time.time(), 3), "tool": str(tool), "ok": bool(ok),
                   "errors": _brief(errors, 3), "warnings": _brief(warnings, 2)}
            self.validations.append(rec)
            if len(self.validations) > self.VALIDATIONS_KEEP:
                self.validations = self.validations[-self.VALIDATIONS_KEEP:]
        except Exception:
            pass

    # ── 结果持久化：代码改动会冷启动进程，内存里的 job 状态会丢 ──
    @staticmethod
    def _loop_brief(lg: Any) -> Dict[str, Any]:
        """循环护栏快照的「留痕摘要」：字段少、体积小（recent_jobs 每项都要塞）。"""
        if not isinstance(lg, dict):
            return {}
        keys = ("readonly_streak", "readonly_max_streak", "readonly_total",
                "dup_blocked", "hard_blocked", "soft_notices", "blocked_steps",
                "aborted", "abort_reason", "no_tool_streak",
                "repeat_blocked", "stale_calls", "stale_aborted",
                "no_progress_streak", "progress_epoch")
        return {k: lg.get(k) for k in keys if k in lg}

    @staticmethod
    def _job_brief(d: Dict[str, Any]) -> Dict[str, Any]:
        """把一份 job 数据压成留痕摘要（滚动历史里每项只保留这些字段）。"""
        tools = d.get("tools")
        vals = d.get("validations")
        return {
            "job_id": d.get("job_id"),
            "state": d.get("state"),
            "summary": str(d.get("summary") or "")[:400],
            "last_tool_error": str(d.get("last_tool_error") or "")[:400],
            "tools": list(tools)[-200:] if isinstance(tools, list) else [],
            "validations": list(vals)[-8:] if isinstance(vals, list) else [],
            "loop_guard": AgentRuntime._loop_brief(d.get("loop_guard")),
            "ts": float(d.get("finished_at") or d.get("started_at") or 0) or time.time(),
        }

    def persist(self):
        try:
            self.loop_stats = self._loop_guard.snapshot() if self._loop_guard else {}
            data = {
                "job_id": self.job_id,
                "state": self.state,
                "summary": self.summary,
                "error": self.error,
                "game": self.game_id,
                "phase": self.phase,
                "started_at": self.started_at,
                "tools": self.tool_log[-200:],
                "last_tool_error": self.last_tool_error,
                "unresolved_semantic": self.unresolved_semantic,  # V4.4.3 P1
                "validations": self.validations[-self.VALIDATIONS_KEEP:],
                "finished_at": self.finished_at,
                "events": self.events[-120:],
                "validation": self.validation or {},
                "objective_diff": self.objective_diff or [],
                # ENG-P0-030：循环护栏快照（只读循环截停的可观测性）
                "loop_guard": self.loop_stats,
            }
            # 滚动留痕（ENG-P0-022）：recent_jobs 保留最近 RECENT_JOBS_KEEP 个 job 的
            # {job_id,state,summary,last_tool_error,tools,ts}，最新的在前；顶层字段仍是
            # 当前 job（restore(job_id) 与前端读法都不变）。
            prev = []
            try:
                old = json.loads(RESULT_FILE.read_text(encoding="utf-8"))
                if isinstance(old, dict):
                    if isinstance(old.get("recent_jobs"), list):
                        prev = old["recent_jobs"]
                    elif old.get("job_id"):
                        prev = [self._job_brief(old)]  # 兼容旧格式（只存了一个 job）
            except Exception:
                prev = []
            cur = self._job_brief(data)
            recent = [cur] + [x for x in prev
                              if isinstance(x, dict)
                              and str(x.get("job_id")) != str(cur.get("job_id"))]
            data["recent_jobs"] = recent[:RECENT_JOBS_KEEP]
            tmp = RESULT_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, RESULT_FILE)
        except Exception:
            pass

    @staticmethod
    def restore(job_id: str = "") -> Optional[Dict[str, Any]]:
        try:
            d = json.loads(RESULT_FILE.read_text(encoding="utf-8"))
            if job_id and str(d.get("job_id")) != str(job_id):
                return None
            return d
        except Exception:
            return None

    # ── 启动 ──
    async def start(self, command: str, session) -> Dict[str, Any]:
        if self.state == "running":
            return {"success": False, "type": "busy", "message": "上一条改造还在进行中",
                    "status": self.status(0)}
        command = (command or "").strip()
        if not command:
            return {"success": False, "type": "rejected", "message": "指令为空"}

        self.state = "running"
        self.job_id = str(int(time.time() * 1000))
        self.events.clear()
        self._seq = 0
        self.command = command
        self.summary = ""
        self.error = ""
        self.validation = {}
        self.objective_diff = []
        self.tool_log = []
        self.last_tool_error = ""
        self.unresolved_semantic = ""
        self.validations = []
        self._eval_guard = EvalRuleGovernor()   # ENG-P0-028：每个 job 独立计数
        self._loop_guard = LoopGuard()          # ENG-P0-030：每个 job 独立的只读循环护栏
        self.loop_stats = {}
        self.steps = 0
        self.started_at = time.time()
        self.finished_at = 0.0
        self.deadline = self.started_at + HARD_BUDGET
        self.game_id = session.game_id
        self._session = session  # D1/D4：供 worker ctx 注入活局快照与指令关键词
        # V4.4.6：复杂度量化 → 动态预算 + 进展感知硬闸阈值
        try:
            self.estimate = estimate_complexity(
                command, session.meta(), _current_game_json(session))
        except Exception:
            self.estimate = ComplexityEstimate(
                tier="small", score=0, signals=[], budget=policy_for_tier("small"))
        self.budget_policy = self.estimate.budget
        self.deadline = self.started_at + self.budget_policy.hard_budget
        self._loop_guard = LoopGuard(
            dup_limit_high=dup_limit_for_tier(self.budget_policy.tier))
        # V4.4.6：草稿留存可续跑（可选继承；无 staging 时完全照旧）
        self.resume_hint = None
        self._resumed_job_id = ""
        try:
            draft = find_resume_draft(self.game_id)
            if draft:
                self.resume_hint = draft
                self._resumed_job_id = str(draft.get("job_id") or "")
                self.emit("info", "检测到未完草稿，可基于草稿续跑",
                          f"job={self._resumed_job_id}, tier={self.estimate.tier}")
        except Exception:
            pass
        self.emit("start", f"收到指令：{command}")

        self.task = asyncio.create_task(self._run(command, session))
        return {"success": True, "type": "started", "job_id": self.job_id,
                "budget": self.budget_policy.hard_budget,
                "tier": self.estimate.tier,
                "resume_job_id": self._resumed_job_id}

    def cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
            self.state = "cancelled"
            self.emit("error", "已取消")

    def _stash_draft(self, state: str) -> None:
        """失败 / 超时 / 截停 / 取消：把未发布 build 留到 staging，绝不碰 active。"""
        try:
            if self.build is None:
                return
            save_staging_draft(self.build.root, job_id=self.job_id,
                               game_id=self.game_id, command=self.command,
                               state=state, error=self.error)
        except Exception:
            pass

    def _maybe_escalate(self, ctx: ToolContext) -> None:
        """写工具成功后按实际写入量单调升档；只放宽上限，不削弱任何门禁。"""
        try:
            changed = ctx.changed_files() or []
            sections: set = set()
            defs_delta = 0
            for f in changed:
                rel = str(f).split(" ")[0]
                if "game.json" in rel:
                    sections.add("game.json")
                parts = rel.split("/")
                if len(parts) >= 2:
                    sections.add(parts[1] if parts[0] == "games" else parts[0])
                if "defs" in rel:
                    defs_delta += 1
            summary = {
                "changed_files": len(changed),
                "touched_sections": len(sections),
                "defs_delta": defs_delta,
                "spawn_count": len(getattr(ctx, "spawned_signatures", []) or []),
            }
            cur_est = ComplexityEstimate(
                tier=self.budget_policy.tier, score=self.estimate.score,
                signals=self.estimate.signals, budget=self.budget_policy)
            new_policy = escalate(cur_est, summary)
            if new_policy.hard_budget > self.budget_policy.hard_budget:
                self.budget_policy = new_policy
                self.deadline = min(self.started_at + ABSOLUTE_MAX_BUDGET,
                                    self.started_at + new_policy.hard_budget)
                self._loop_guard.dup_limit_high = max(
                    self._loop_guard.dup_limit_high,
                    dup_limit_for_tier(new_policy.tier))
                self.emit("info", f"实测写入量触发预算升档：{new_policy.tier}"
                          f"（{new_policy.hard_budget:.0f}s / {new_policy.max_steps} 步）")
        except Exception:
            pass

    # ── 主流程 ──
    async def _run(self, command: str, session):
        t0 = time.time()
        try:
            # V4.4.6：草稿续跑闭环——新 build 以草稿目录为起点，create_build 只从
            # base_dir 取 games/ 与 static/，core/agent/main.py 恒取 APP_ROOT。
            base = session.build_dir
            if self.resume_hint:
                draft_dir = Path(self.resume_hint.get("path") or
                                 (STAGING_DIR / str(self.resume_hint["job_id"])))
                if draft_dir.is_dir() and (draft_dir / "games").is_dir():
                    base = draft_dir
                    self.emit("info", "已基于草稿续跑", str(draft_dir))
            self.emit("build", "复制当前版本，准备隔离工作区", base.name)
            self.build = create_build(base)
            # V3-06：主理人与所有工人共享同一份快速通道资格，工人写 .py /
            # 新字段同样会取消本轮资格，防止「主理人只做 replace」假阳性。
            self._fast_state = FastPathState()
            ctx = ToolContext(self.build, self.game_id, role="orchestrator",
                              fast_state=self._fast_state)
            ctx.command = command  # D4：本轮指令原文，供工具层判断换子指令
            ctx.spawn_hook = lambda tasks: self._spawn(tasks)
            ctx.validate_hook = lambda: self._validate(self.build, self._guess_game())
            ctx.finish_hook = lambda: self._finish(ctx, session)
            # D1：闭包注入活局 state（ctx 本身不持有 session）。get_state 的
            # live 模式据此读到活局真实 type，而非 initial 配置。
            ctx.live_state_hook = lambda: _live_state_snapshot(session)

            meta = session.meta()
            changed = self.build.changed_files()
            hint = prompts.PLANNER_HINT.format(
                command=command,
                game_id=self.game_id,
                game_name=meta.get("name", self.game_id),
                w=meta.get("width", 9), h=meta.get("height", 10),
                interaction=meta.get("interaction", "move"),
                games=", ".join(g["id"] for g in meta.get("games", [])),
                changed=f"{len(changed)} 个文件" if changed else "无",
            )

            messages: List[Dict[str, Any]] = [
                {"role": "system", "content": prompts.system_prompt()},
                {"role": "user", "content": context_notes.inject_into(hint, self.game_id)},
            ]
            # V4.4.6：按复杂度分档注入执行协议（small 维持原快约束，不注入）
            scale = prompts.scale_protocol(self.estimate)
            if scale:
                messages.append({"role": "user", "content": scale})
            if self.resume_hint:
                messages.append({"role": "user", "content": RESUME_HINT_TMPL.format(
                    job_id=self.resume_hint.get("job_id", ""),
                    state=self.resume_hint.get("state", ""))})
            # V4.4.6：eval_rule 配额随复杂度档位动态确定
            self._eval_guard = EvalRuleGovernor(quota=self.budget_policy.eval_quota)
            breaker = ValidateLoopBreaker()  # validate 死结软熔断（只注入引导，不硬拦）
            # V4.4.6 进展感知精确闸：真卡死才 abort，有进展的复杂任务不误拦
            loop_guard = self._loop_guard

            for step in range(ABSOLUTE_MAX_ORCH_STEPS):
                if step >= self.budget_policy.max_steps:
                    break
                if time.time() > self.deadline - RESERVE_FOR_DELIVERY:
                    self.emit("warn", "接近时间上限，进入收口")
                    break
                if ctx.finished:
                    break
                self.steps = step + 1
                if step == 0 and FIRST_TURN_THINK:
                    self.emit("info", "正在理解指令 · 语义消歧与后果预演（首轮深度思考）")
                msg = await self._chat(messages, "主理人", first=(step == 0))
                calls = CLIENT.parse_tool_calls(msg)
                _am: Dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                    "tool_calls": msg.get("tool_calls") or [],
                }
                # DeepSeek thinking 模式：多轮工具调用必须原样回传
                # reasoning_content，否则网关返回 HTTP 400。
                if msg.get("reasoning_content"):
                    _am["reasoning_content"] = msg["reasoning_content"]
                messages.append(_am)

                if not calls:
                    txt = (msg.get("content") or "").strip()
                    self.emit("info", f"模型未调用工具：{txt[:80] or '(空)'}")
                    if ctx.validation.get("ok"):
                        self.emit("info", "模型给出结论，自动交付")
                        ctx.finished = True
                        ctx.summary = txt[:160] or "已按要求完成改造"
                        if ctx.finish_hook:
                            await ctx.finish_hook()
                        break
                    # V4.3.0：无工具轮**不再截停**（旧 no-tool=3 误杀已删除）；只提醒。
                    loop_guard.note_no_tool(validation_ok=False)
                    messages.append({"role": "user", "content":
                                     "不要只解释。请立即用工具实施改动，然后 compile_rules() 并 finish()。"})
                    continue

                # 只读工具并发执行，写操作串行，保证依赖顺序
                if all(c["name"] in READ_ONLY_TOOLS for c in calls):
                    for c in calls:
                        self.emit("tool", self._label(c), self._snippet(c))
                    results = await asyncio.gather(*[
                        self._run_tool(ctx, c) for c in calls])
                    for c, r in zip(calls, results):
                        if r.startswith("ERROR"):
                            self.emit("warn", f"{c['name']} 失败", r[:160])
                        messages.append({"role": "tool", "tool_call_id": c["id"], "content": r})
                else:
                    for c in calls:
                        self.emit("tool", self._label(c), self._snippet(c))
                        r = await self._run_tool(ctx, c)
                        messages.append({"role": "tool", "tool_call_id": c["id"], "content": r})
                        # V4.4.6：写工具成功后按实际写入量单调升档（只放宽上限）
                        if (c["name"] not in READ_ONLY_TOOLS
                                and c["name"] != "finish"
                                and not r.startswith("ERROR")
                                and not r.startswith("FAILED")):
                            self._maybe_escalate(ctx)
                        if ctx.finished:
                            break

                # ── V4.3.0：唯一硬闸 = 同一 loop_call_key 连续 200 次 ──
                # 软禁令/无工具/stale/只读软硬/短阈值失败全部停用，只有完全重复
                # 卡死才可能 abort；普通细改一律放行。
                all_ro = all(c["name"] in READ_ONLY_TOOLS for c in calls)
                loop_guard.note_step(all_readonly=all_ro)   # 兼容旧 API（自身 no-op）
                if loop_guard.should_abort():
                    self.emit("warn", "完全重复调用循环，已自动截停",
                              loop_guard.abort_reason[:200])
                    break

                # validate 死结软熔断：仅在本步真跑了 validate 时观测（避免把上一步
                # 残留的 self.validation 重复计数）；只注入引导，不硬拦 finish。
                if any(c["name"] == "validate" for c in calls) and not ctx.finished:
                    nudge = breaker.observe(self.validation)
                    if nudge:
                        # V4.4.3 P0：校验死结属软提示，不再 emit warn（用户步骤流的
                        # ⏳ 循环误报根因之一），也不再注入 messages；静默留痕供复盘。
                        self.loop_stats["validate_breaker_streak"] = breaker.streak

                # 预算护栏（V4.4.0 契约 §3①）：本轮尚未成功派工 → 引导派工，而非
                # 自己逐条 write_file 微调。触发条件从「未写文件」改为「未派工」：
                # 写了文件不再让提示永久消失（dispatched 只在 spawn_workers 成功时置位）。
                if (self.estimate.tier in ("small", "medium")
                        and not getattr(ctx, "dispatched", False)
                        and step >= 3 and step % 2 == 1):
                    messages.append({"role": "user", "content":
                                     "停止继续探索。多写点改造请立即用 spawn_workers 按分区/"
                                     "互不重叠文件派工分工，你只做消歧→拆分→集成→compile→finish；"
                                     "只有单分区单写点的小改才自己定点改。契约已在系统说明里，"
                                     "不需要再读平台源码。"})

            if not ctx.finished:
                # V4.4.6：进展感知硬闸（同 key 连续重复且零进展达阈值）才走到这里
                if loop_guard.should_abort():
                    self.state = "error"
                    self.error = (loop_guard.abort_reason or LOOP_ABORT_DEFAULT_MSG)
                    self.emit("error", "检测到完全重复调用循环，已自动截停（本轮未发布）",
                              self.error)
                    self.finished_at = time.time()
                    self._stash_draft("aborted")
                    return
                over_time = time.time() > self.deadline - RESERVE_FOR_DELIVERY
                reason = ("时间预算用尽" if over_time
                          else f"步数用尽（{self.budget_policy.max_steps} 步）")
                # 默认不发布（ENG-P0-015）：步数/时间耗尽的「已交付当前进度」兜底发布
                # 曾把没做完的版本以 job=done 发到线上并写上下文笔记（QA-LIVE-002 C1：
                # 五子棋连五判胜未实现却「校验通过，已发布生效」）。现在一律不发布：
                # 不发 build / 不写笔记 / 不入回滚栈，当前版本保持不变，job 记 error。
                self.state = "error"
                self.error = (f"未能在预算内完成可交付的改动（{reason}；"
                              "本轮改动未发布，当前版本保持不变）")
                self.emit("error", "预算耗尽，本轮改动未发布", self.error)
                self.finished_at = time.time()
                self._stash_draft("budget_exhausted")
                return

            self.state = "done" if not self.error else "error"
            self.finished_at = time.time()
            if self.state == "done" and self._resumed_job_id:
                clear_resume_draft(self._resumed_job_id)
                self._resumed_job_id = ""
            self.emit("done", self.summary or "改造完成",
                      f"耗时 {self.finished_at - self.started_at:.1f}s")
        except asyncio.CancelledError:
            self.state = "cancelled"
            self.emit("error", "任务已取消")
            self._stash_draft("cancelled")
        except Exception as e:
            traceback.print_exc()
            self.state = "error"
            self.error = f"{type(e).__name__}: {e}"
            self.emit("error", "执行失败", self.error)
            self._stash_draft("error")
        finally:
            self.finished_at = self.finished_at or time.time()
            self.persist()
            gc()

    async def _chat(self, messages: List[Dict[str, Any]], who: str,
                    first: bool = False) -> Dict[str, Any]:
        # 分级推理：仅「第一轮·理解指令」开思考做语义消歧与后果预演；
        # 后续执行轮与全部工人轮保持快答，控制总耗时。
        think = FIRST_TURN_THINK if first else AGENT_THINK
        effort = FIRST_TURN_EFFORT if first else AGENT_EFFORT
        remain = self.deadline - time.time() - RESERVE_FOR_DELIVERY
        if remain < 8:
            raise LLMError("时间预算不足")
        try:
            return await CLIENT.chat(messages, TOOLS, temperature=0.25, max_tokens=8192,
                                     think=think, effort=effort,
                                     timeout=min(120.0, remain))
        except LLMError as e:
            remain = self.deadline - time.time() - RESERVE_FOR_DELIVERY
            if remain < 12:
                raise
            self.emit("warn", f"{who}调用失败，重试一次", str(e)[:200])
            return await CLIENT.chat(messages, TOOLS, temperature=0.2, max_tokens=8192,
                                     think=think, effort=effort,
                                     retries=1, timeout=min(120.0, remain))

    async def _guarded_dispatch(self, ctx: ToolContext, name: str,
                                args: Dict[str, Any],
                                eval_guard: Optional[EvalRuleGovernor] = None,
                                loop_guard: Optional[LoopGuard] = None) -> str:
        """工具分发的两道护栏（V4.4.6 进展感知 + 双重护栏统一）：

          · eval_rule 专属：先走 EvalRuleGovernor（dup/soft/hard/quota 统一口径），
            再走 LoopGuard 的进展感知硬闸兜底；LoopGuard 对 eval_rule 关闭第 4 次
            缓存短路，避免屏蔽配额判定，两者口径一致、不得互相屏蔽；
          · 其它只读工具：LoopGuard 进展感知（不同参数=进展，同 key 零进展累加，
            硬闸 ≥ dup_limit_high 才 abort；第 4 次起缓存 + notice，写后失效）；
          · 推进类工具（write_file / patch_rules / edit_file / compile_rules /
            validate / finish / spawn_workers …）**永不被拦** → 不会死锁。

        eval_guard / loop_guard 可显式传入（工人用各自独立实例，避免并发互相累加）；
        缺省用 self._eval_guard / self._loop_guard（兼容旧 2–3 参直调）。
        """
        lguard = loop_guard if loop_guard is not None else self._loop_guard
        eguard = eval_guard if eval_guard is not None else self._eval_guard
        args = args or {}

        # ① eval_rule：先 EvalRuleGovernor，再 LoopGuard 硬闸兜底（口径统一）
        if name == "eval_rule":
            b_e = eguard.before(args)
            if b_e is not None:
                self.loop_stats["eval_guard_block"] = eguard.last_block
                return b_e
            b_l = lguard.before(name, args, cache_shortcut=False)
            if b_l is not None:
                if lguard.last_action == "abort":
                    self.emit("warn", "完全重复调用循环，已自动截停", b_l[:160])
                return b_l
            r = await dispatch(ctx, name, args)
            r = eguard.after(args, r)
            if eguard.last_notice:
                self.loop_stats["eval_guard_streak"] = eguard.streak
            return lguard.after(name, args, r)

        # ② 其它工具：LoopGuard 进展感知入口；写工具 / 检查工具永不在此被拦
        blocked = lguard.before(name, args)
        if blocked is not None:
            if lguard.last_action == "abort":
                self.emit("warn", "完全重复调用循环，已自动截停", blocked[:160])
            return blocked

        if name in READ_ONLY_TOOLS:
            r = await dispatch(ctx, name, args)
            return lguard.after(name, args, r)

        # ③ 写类 / 检查类：dispatch **之后** 再判定：
        #    · 写工具成功 / 编译成功 → on_progress 清零并失效只读缓存；
        #    · EvalRuleGovernor.observe_other 保持旧语义（只读工具不清零连续计数）。
        r = await dispatch(ctx, name, args)
        lguard.after_tool(name, args, r)
        eguard.observe_other(name, getattr(ctx, "writes", None))
        return r

    async def _run_tool(self, ctx: ToolContext, call: Dict[str, Any]) -> str:
        name = call["name"]
        if name == "spawn_workers":
            self.emit("spawn", f"派出 {len(call['args'].get('tasks') or [])} 个工人并行施工")
        if name == "validate":
            self.emit("check", "开始校验构建")
        if name == "finish":
            self.emit("check", "校验并发布")
        r = await self._guarded_dispatch(ctx, name, call.get("args") or {})
        self._note_tool(name, call.get("args") or {}, r)
        if name == "compile_rules":
            ok_c = bool(getattr(ctx, "last_compile_ok", False))
            self._note_validation("compile_rules", ok_c,
                                  None if ok_c else [getattr(ctx, "last_compile_detail", "") or r],
                                  None)
        if name in ("validate", "finish"):
            ok = not r.startswith("FAILED") and not r.startswith("ERROR")
            self.emit("check", "校验通过" if ok else "校验未通过", r[:400])
        return r

    # ── 工人 ──
    async def _spawn(self, tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        max_workers = self.budget_policy.max_workers
        sem = asyncio.Semaphore(max_workers)

        async def one(t: Dict[str, Any]) -> Dict[str, Any]:
            async with sem:
                return await self._worker(t)

        results = await asyncio.gather(*[one(t) for t in tasks[:max_workers]],
                                       return_exceptions=True)
        out = []
        for t, r in zip(tasks, results):
            if isinstance(r, Exception):
                out.append({"id": t.get("id"), "ok": False, "summary": f"{type(r).__name__}: {r}"})
            else:
                out.append(r)
        # spawn 成功 = 实质进展：清零无进展连击
        self._loop_guard.on_progress("spawn_workers")
        return out

    async def _worker(self, task: Dict[str, Any]) -> Dict[str, Any]:
        wid = task.get("id") or f"w{int(time.time()*1000)%10000}"
        files = task.get("files") or []
        goal = task.get("goal") or ""
        self.emit("worker", f"工人 {wid} 开始：{goal[:60]}")
        ctx = ToolContext(self.build, self.game_id, role="worker", allowed_files=files,
                          fast_state=getattr(self, "_fast_state", None))
        # D4：工人也要继承本轮指令，写引擎文件时给同样的强 warn。
        ctx.command = self.command
        # D1：工人可用 live 模式核对活局真值（与 orchestrator 同一份活局）。
        _sess = getattr(self, "_session", None)
        if _sess is not None:
            ctx.live_state_hook = lambda: _live_state_snapshot(_sess)
        messages: List[Dict[str, Any]] = [
            # 工人用精简系统提示词（含引擎契约与自由度契约），不再吃全量主提示词：
            # 每个工人每次调用省 ~6K tokens，且独立稳定前缀仍可命中上下文缓存。
            {"role": "system", "content": prompts.worker_system()},
            {"role": "user", "content": prompts.worker_task_prompt(
                goal, files, task.get("context", ""), task.get("impacts", ""),
                scope=task.get("scope", ""),
                skill_ids=task.get("skill_ids") or [],
                command=self.command)},
        ]
        worker_cap = max(160.0, min(360.0, self.budget_policy.hard_budget * 0.4))
        deadline = min(time.time() + worker_cap, self.deadline - 12)
        # ENG-P0-030：工人**不共享**主理人的护栏 —— 4 个并发 worker 若共用一份计数会
        # 互相累加误伤（且主循环的 streak 会被工人调用污染）。各自独立实例，按档定配额/阈值。
        w_eval = EvalRuleGovernor(quota=self.budget_policy.eval_quota)
        w_loop = LoopGuard(dup_limit_high=dup_limit_for_tier(self.budget_policy.tier))
        try:
            for step in range(self.budget_policy.max_worker_steps):
                if time.time() > deadline or ctx.reported:
                    break
                left = max(10.0, min(150.0, deadline - time.time()))
                msg = await CLIENT.chat(messages, TOOLS, temperature=0.25,
                                        max_tokens=8192, think=AGENT_THINK,
                                        effort=AGENT_EFFORT, timeout=left)
                calls = CLIENT.parse_tool_calls(msg)
                _am = {"role": "assistant", "content": msg.get("content") or "",
                       "tool_calls": msg.get("tool_calls") or []}
                if msg.get("reasoning_content"):
                    _am["reasoning_content"] = msg["reasoning_content"]
                messages.append(_am)
                if not calls:
                    break
                for c in calls:
                    r = await self._guarded_dispatch(ctx, c["name"], c.get("args") or {},
                                                     eval_guard=w_eval, loop_guard=w_loop)
                    self._note_tool(c["name"], c.get("args") or {}, r, who=str(wid))
                    if c["name"] == "compile_rules":
                        ok_c = bool(getattr(ctx, "last_compile_ok", False))
                        self._note_validation(
                            "worker:compile_rules", ok_c,
                            None if ok_c else [getattr(ctx, "last_compile_detail", "") or r],
                            None)
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": r})
                    if ctx.reported:
                        break
                # 工人侧 V4.3.0：只有「同 key 连续 200 次」会截停；空转/只读不再截停
                w_all_ro = all(c["name"] in READ_ONLY_TOOLS for c in calls)
                w_loop.note_step(all_readonly=w_all_ro)   # 兼容旧 API（自身 no-op）
                if w_loop.should_abort():
                    self.emit("warn", f"工人 {wid} 循环截停",
                              (w_loop.abort_reason or "")[:200])
                    break
            if w_loop.should_abort():
                summary = f"循环截停：{w_loop.abort_reason}"
                self.emit("worker", f"工人 {wid} 循环截停", summary[:160])
                return {"id": wid, "ok": False, "summary": summary, "files": files}
            summary = ctx.reported or "（未汇报，已按任务写入文件）"
            self.emit("worker", f"工人 {wid} 完成", summary[:160])
            return {"id": wid, "ok": True, "summary": summary, "files": files}
        except Exception as e:
            self.emit("warn", f"工人 {wid} 失败", str(e)[:160])
            return {"id": wid, "ok": False, "summary": f"{type(e).__name__}: {e}", "files": files}

    def _guess_game(self) -> str:
        # 按改动分布推断本次要校验的棋种（新建棋种时尤其重要）
        try:
            counts = {}
            for f in self.build.changed_files():
                parts = f.split("/")
                if len(parts) > 2 and parts[0] == "games":
                    counts[parts[1]] = counts.get(parts[1], 0) + 1
            if counts:
                return max(counts, key=counts.get)
        except Exception:
            pass
        return self.game_id

    # ── 校验 / 发布 ──
    async def _validate(self, build: Build, game_id: str) -> Dict[str, Any]:
        res = await run_validation(build, game_id, deep=True, deadline=self.deadline)
        self.validation = res
        self._note_validation("validate", bool((res or {}).get("ok")),
                              (res or {}).get("errors"), (res or {}).get("warnings"))
        return res

    async def _finish(self, ctx: ToolContext, session) -> str:
        # V3-06：换棋种永远走全量校验（即便本轮 patch 全是已有字段值替换）。
        fast = is_fast_path(ctx) and not (ctx.target_game and ctx.target_game != ctx.game_id)
        if ctx.target_game:
            if not (self.build.root / "games" / ctx.target_game / "engine.py").exists():
                ctx.finished = False
                return f"ERROR: 棋种 {ctx.target_game} 不存在（缺少 games/{ctx.target_game}/engine.py）"
            self.game_id = ctx.target_game
        # 无改动轮（探针/问答型指令）：没有任何文件变化 → 不校验、不发布、
        # 不写笔记、不入回滚栈。2026-12 QA-LIVE-002 实案：探针轮 finish 也会
        # push 同内容 build + 写一条「本轮改动：无」的笔记，既污染回滚栈又稀释
        # 上下文笔记信号。这里直接返回「无变化」，把本轮结论放在 summary 里。
        try:
            changed = self.build.changed_files()
        except Exception:
            changed = []
        if not changed:
            self.summary = ctx.summary or "本轮没有修改任何文件"
            self.validation = {"ok": True, "errors": [], "warnings": [],
                               "stats": {}, "ms": 0, "no_change": True}
            self.emit("info", "本轮没有文件改动：不发布新版本、不写笔记、不入回滚栈",
                      self.summary[:160])
            ctx.finished = True
            return ("OK 无变化：本轮没有修改任何文件，未校验/未发布/未写笔记/未入回滚栈"
                    "（当前版本保持不变）。")
        # V4.4.3 P1：编译门禁只守语法，抓不到 eval_rule 运行时的引用/原语错误。
        # 若本 job 仍有未修复的语义致命错误 → 禁止 finish，原样推回让 Agent 修复后
        # 重新 eval_rule 验证（成功求值会清除该状态位）。堵「显示完成/实际没达成目的」。
        if self.unresolved_semantic:
            ctx.finished = False
            self.emit("warn", "未修复的语义错误，禁止 finish", self.unresolved_semantic[:160])
            return ("FAILED: 本轮还有未修复的语义错误（eval_rule 运行时报出，编译门禁抓不到），"
                    "禁止 finish。请按错误修正规则后重新调用 eval_rule 验证成功，再 finish。\n"
                    + self.unresolved_semantic)
        if fast:
            # 编译门禁已在 compile_rules / tools.finish 守过（last_compile_ok is True）；
            # 这里仍省掉慢速 deep validate（check_python/check_configs/HTTP 冒烟等），
            # **但绝不跳过规则自检**（ENG-P0-014 补漏）：
            # fast 通道的前提就是 rules_modified（game.json 等 SSOT 被改过），而
            # 「开局即终局」「第 1 手就分出胜负」这类胜负条件缺陷只有跑引擎自检
            # （tools/selftest.py）才看得出——旧实现直接 res={"ok":True} 放行，
            # 等于给硬校验开了后门。这里复用 check_engine（同一份 selftest，实测
            # ≈1.4s），把 errors/warnings/stats 并入 self.validation；失败走与
            # 非 fast 路径完全相同的 FAILED 分支（不发布）。
            try:
                eng = await asyncio.to_thread(check_engine, self.build, self.game_id)
            except Exception as e:
                eng = {"ok": False, "errors": [f"快速通道规则自检执行失败: {e}"],
                       "warnings": [], "stats": {}}
            eng_errs = list(eng.get("errors") or [])
            eng_warns = list(eng.get("warnings") or [])
            eng_ok = bool(eng.get("ok")) and not eng_errs
            res = {"ok": eng_ok, "errors": eng_errs, "warnings": eng_warns,
                   "stats": eng.get("stats") or {}, "ms": 0,
                   "fast_rule_check": True}
            self.validation = res
            self._note_validation("finish", eng_ok, eng_errs, eng_warns)
        else:
            res = await self._validate(self.build, self.game_id)
        # V4.3.0 契约 §4.5：validate / 规则自检结果**只注入、不阻断** finish 与发布。
        # 唯一的发布硬门禁是 compile_rules() 的语法错（在 tools.finish 里由
        # last_compile_ok 守住，见 tools.py:_dispatch finish）。这里即使校验有 errors
        # 也照常 publish，仅 emit 告警并把内容附在 OK 文案里供玩家/Agent 参考。
        info_tail = ""
        if not res.get("ok"):
            all_errs = list(res.get("errors") or [])
            env_errs, build_errs = classify_validation_errors(all_errs)
            self.emit("warn", "校验未通过（V4.3.0：仅告警、不阻断发布）",
                      "；".join(str(e)[:120] for e in (all_errs or ["（无明细）"])[:3]))
            info_tail = ("\n⚠ 校验未通过但按自由度契约照常发布"
                         "（如确有问题请玩家手动撤回）：\n"
                         + "\n".join(f"- {e}" for e in all_errs[:6]))
            if env_errs and not build_errs:
                info_tail += "\n环境/门禁类错误由人工处理，请勿改 main.py / core/ 绕过。"
        target = ctx.summary or "已按要求完成改造"
        try:
            await self._publish(session, target)
        except PublishError as e:
            ctx.finished = False
            return f"FAILED: {e}"
        warnings = list(res.get("warnings") or [])
        if warnings:
            info_tail += ("\n⚠ 校验告警（仅供参考）：\n"
                          + "\n".join(f"- {w}" for w in warnings[:6]))
        if fast:
            return ("OK 已发布（快速通道：仅字段值替换）" + info_tail)
        return "OK 已发布，页面将自动刷新" + info_tail

    async def _publish(self, session, summary: str):
        # 兜底：没有任何文件改动就不发布（不 promote / 不写笔记 / 不入回滚栈）。
        # 调用方（_finish / 步数兜底路径）都已先判 changed_files，这里再守一道，
        # 防止探针/无改动轮污染构建栈与笔记。
        try:
            if not self.build.changed_files():
                self.emit("info", "没有文件改动：跳过发布（不写笔记、不入回滚栈）")
                return
        except Exception:
            pass
        need_restart = False
        try:
            need_restart = self.build.needs_restart()
        except Exception:
            pass
        reset_rules = False
        try:
            reset_rules = self.build.touches_rules()
        except Exception:
            pass
        layout_changed = False
        try:
            layout_changed = self.build.touches_initial_layout()
        except Exception:
            pass

        stats = (self.validation or {}).get("stats") or {}
        expect = stats.get("opening") or {}
        expect_cnt = stats.get("piece_counts") or {}

        # 发布前的期望类型分布：此刻 engine 还指向旧构建，用它做换子增量基线。
        # 必须在 promote()/hot_publish() 之前取，否则拿到的已经是新构建了。
        old_expected: Dict[str, int] = {}
        # D2 客观 diff 的 before：旧构建的开局 state + 旧配置。
        diff_before_state: Dict[str, Any] = {}
        diff_before_configs: Dict[str, Any] = {}
        try:
            diff_before_state = copy.deepcopy(session.engine.new_state() or {})
            old_expected = alive_type_counts(diff_before_state)
        except Exception:
            pass
        try:
            diff_before_configs = copy.deepcopy(session.configs or {})
        except Exception:
            pass

        promote(self.build, self.game_id)
        # 发布前留一份对局快照：自检失败回滚时原样恢复，绝不重开
        state_before = copy.deepcopy(session.state)
        merged = hot_publish(session, rules_changed=reset_rules,
                             layout_changed=layout_changed, emit=self.emit)
        self.summary = summary
        self.validation = self.validation or {}

        # D2/D3：客观变更清单 —— 新构建开局 state/config 与发布前对比。
        # 走的是构建配置口径（Agent 实际写了什么），与 summary 自述对账；
        # 与下方 mismatch（活局是否体现）是两件事，互不干扰。
        diff_after_state: Dict[str, Any] = {}
        diff_after_configs: Dict[str, Any] = {}
        try:
            diff_after_state = copy.deepcopy(session.engine.new_state() or {})
        except Exception:
            pass
        try:
            diff_after_configs = copy.deepcopy(session.configs or {})
        except Exception:
            pass
        self.objective_diff = compute_objective_diff(
            diff_before_state, diff_after_state,
            diff_before_configs, diff_after_configs)

        # 发布后自检：同一进程里热重载出来的行为必须与干净子进程里的自检一致。
        # 两种处置严格分开（用户铁律）：
        #   dead（走法归零）= 玩家能明确感知的卡死故障 → 保留回滚；
        #   mismatch（换子没体现/视觉无变化）= 只告警，绝不回滚或中断发布 ——
        #   中断/重置棋局比「视觉上没变化」更糟。
        dead: List[str] = []
        mismatch: List[str] = []
        if not need_restart and expect:
            got = _opening_sig(session)
            got_cnt: Dict[str, int] = {}
            for p in session.state.get("pieces", []):
                got_cnt[p.get("type")] = got_cnt.get(p.get("type"), 0) + 1
            dead = [t for t, v in expect.items()
                    if v > 0 and expect_cnt.get(t, 0) > 0
                    and got_cnt.get(t, 0) > 0 and got.get(t, 0) == 0]
        # 活局类型分布一致性：换子必须真的落到当前对局。旧自检只比对
        # 「有没有走法」，从不比对活局 type —— 配置改了 type、热并入却
        # 没搬过去，也能一路绿灯上线（2026-11-11「兵换炮没生效」实案）。
        # 不再受 layout_changed 门控（基线污染时它是 false，会把 warn 一并跳过）：
        # ① 发布前后期望增量是否落到活局（原口径）；
        # ② 直接按 id 比对 active 期望 type 与活局 type（抓 build 间无 diff 的场景）。
        # 不依赖代码重启，故 need_restart 时也要查；只告警，不回滚。
        try:
            new_expected = alive_type_counts(session.engine.new_state() or {})
        except Exception:
            new_expected = {}
        mismatch = sorted(set(
            live_type_mismatch(old_expected, new_expected,
                               alive_type_counts(state_before),
                               alive_type_counts(session.state))
        ) | set(_live_type_drift(session)))
        # V4.3.0 契约 §4.5：dead（走法归零）从自动回滚**降级为仅告警** ——
        # 不 rollback_last、不 reload、不抛 PublishError、不中断发布；自由度优先，
        # 由玩家手动撤回兜底。这里保留死棋的可观测证据，棋局照常继续。
        if dead:
            self.emit("warn", "发布后自检发现疑似死锁（V4.3.0：仅告警、不回滚）",
                      "、".join(dead) + " 线上走法为零；请检查引擎走法分支，"
                      "如需撤销请玩家手动撤回")

        # mismatch：换子没落到活局（含阵亡棋子换子、视觉无变化）——只告警。
        # 绝不回滚 / 不抛 PublishError / 不中断发布：玩家感受到的卡顿比「没变化」
        # 更糟；告警只给开发者在主理人面板排查用，棋局照常继续。
        if mismatch:
            self.emit("warn", "换子未在活局体现（发布照常完成，棋局未中断）",
                      "、".join(mismatch)
                      + " 新兵种未在活局体现（常见于该棋子已阵亡）；仅告警，不回滚")

        # D2：客观 diff vs AI 自述对账 —— 只 warn，绝不回滚 / 抛错 / 中断 publish。
        # 「summary 声称换象但客观无人变象」「客观误伤了炮但 summary 没提」都在此亮出。
        try:
            _note = summary_diff_mismatch(summary, self.objective_diff)
            if _note:
                self.emit("warn", "客观变更核对：" + _note + "（发布照常完成，以客观变更为准）",
                          json.dumps(self.objective_diff, ensure_ascii=False)[:600])
        except Exception:
            pass  # 对账失败不影响发布，铁律优先

        self.emit("publish", "已发布新版本", summary)
        # 上下文笔记（P0-C）：发布成功后起一个**不阻塞**的后台任务，让 LLM 把本轮
        # 改动压成五行短笔记落盘；下一轮改造时注入 user 侧（不进 system 前缀）。
        try:
            meta_now: Dict[str, Any] = {}
            try:
                meta_now = session.meta()
            except Exception:
                pass
            diff_txt = ""
            try:
                diff_txt = json.dumps(self.objective_diff or {}, ensure_ascii=False)[:900]
            except Exception:
                pass
            context_notes.schedule_write(
                self.game_id, summary=summary, diff_summary=diff_txt,
                game_meta=meta_now, on_log=lambda k, t, d="": self.emit(k, t, d))
        except Exception:
            pass  # 笔记只是增益，任何异常都不能影响发布结果
        # V4.3.0 §4.3：与上方的上下文回写**并行**的非阻塞后台自进化；与玩家等待解耦。
        # 输入脱敏（只取摘要，不含棋盘/密钥），产物只进 evolved/ + EVOLVE_LOG.jsonl。
        try:
            schedule_skill_evolve(
                job_id=self.job_id, summary=summary, objective_diff=diff_txt,
                validations=self.validations, state="done",  # 已走完发布 = 成功轨迹
                tool_log=self.tool_log,
                on_log=lambda k, t, d="": self.emit(k, t, d))
        except Exception:
            pass  # 自进化只是增益，任何异常都不能影响发布结果
        # 裁判文件被动过要在结果里亮出来，不允许静默
        touched_judge = [f for f in self.build.changed_files()
                         if f.startswith("tools/")]
        if touched_judge:
            self.emit("warn", "自检脚本被本次改动修改（修 harness 自身 bug 属合法，"
                              "放宽断言属违规）", "、".join(touched_judge))
            self.summary = (self.summary or "") + "（注意：tools/ 自检脚本被修改）"
        if need_restart:
            self.persist()          # 重启会清空内存状态，先把结果落盘给前端
            self.emit("info", "代码有改动，正在重启服务（约 1 秒）")
            _apply_core_changes(self.build)
            _schedule_restart()

    # ── 回滚 ──
    def rollback_last(self):
        ok, msg = rollback_last()
        if ok:
            # 撤回修改：笔记描述的已是被撤掉的那一版 → 一起删（读侧得到空串）
            try:
                context_notes.clear_note(self.game_id)
            except Exception:
                pass
        return ok, msg

    # ── 展示辅助 ──
    @staticmethod
    def _label(c: Dict[str, Any]) -> str:
        a = c.get("args") or {}
        n = c["name"]
        if n == "write_file":
            return f"写入 {a.get('path')}"
        if n == "edit_file":
            return f"修改 {a.get('path')}"
        if n == "read_file":
            return f"查看 {a.get('path')}"
        if n == "patch_config":
            return f"改配置 {a.get('name')}"
        if n == "spawn_workers":
            return f"派出 {len(a.get('tasks') or [])} 个工人"
        return n

    @staticmethod
    def _snippet(c: Dict[str, Any]) -> str:
        a = c.get("args") or {}
        s = a.get("goal") or a.get("path") or a.get("name") or ""
        return str(s)[:120]


# ── D2/D3：客观变更 diff（发布前后按 id 的 type/name + 关键规则配置） ──
# 只做「客观事实 vs AI 自述」的核对与展示，绝不参与 dead/mismatch 的回滚判定。

_PIECE_FIELDS = ("type", "name", "side", "is_alive", "position")
_RULE_FIELDS = ("crossed_river", "sym")  # 换子常顺带改的关键规则字段


def _index_pieces(state: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for p in ((state or {}).get("pieces") or []):
        if isinstance(p, dict) and p.get("id"):
            out[str(p["id"])] = p
    return out


def _config_piece_rules(configs: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """把 pieces_*.json 里每种棋子的关键规则字段摊平成 {type: {field: val}}。

    覆盖 pieces / custom_pieces 两种写法；只取 crossed_river / sym 这类换子时
    容易被顺手改坏、且玩家能感知的字段。
    """
    out: Dict[str, Dict[str, Any]] = {}
    configs = configs or {}
    for cfg_name in ("pieces_red", "pieces_black"):
        cfg = configs.get(cfg_name) or {}
        entries = []
        if isinstance(cfg.get("pieces"), dict):
            entries += [(str(k), v) for k, v in cfg["pieces"].items() if isinstance(v, dict)]
        for cp in (cfg.get("custom_pieces") or []):
            if isinstance(cp, dict) and cp.get("type"):
                entries.append((str(cp["type"]), cp))
        for ptype, entry in entries:
            slot = out.setdefault(ptype, {})
            for fld in _RULE_FIELDS:
                if fld in entry:
                    slot[fld] = entry[fld]
    return out


def compute_objective_diff(before_state: Optional[Dict[str, Any]],
                           after_state: Optional[Dict[str, Any]],
                           before_configs: Optional[Dict[str, Any]] = None,
                           after_configs: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """客观棋子/规则变更清单。纯函数、可独立测试。

    返回形如：
      [{"id":"b_cannon_1","field":"type","from":"cannon","to":"soldier"},
       {"id":"b_cannon_1","field":"name","from":"炮","to":"卒"},
       {"id":"r_soldier_2","field":"presence","from":None,"to":"removed"},
       {"scope":"rules","id":"horse","field":"crossed_river","from":False,"to":True}]
    before_state 必须在 promote() 之前取（此刻 engine 还指向旧构建）。
    """
    diff: List[Dict[str, Any]] = []
    old = _index_pieces(before_state)
    new = _index_pieces(after_state)
    for pid in sorted(set(old) | set(new)):
        op, np = old.get(pid), new.get(pid)
        if op is None:
            diff.append({"id": pid, "field": "presence", "from": None, "to": "added"})
            continue
        if np is None:
            diff.append({"id": pid, "field": "presence", "from": "present", "to": "removed"})
            continue
        for fld in _PIECE_FIELDS:
            ov, nv = op.get(fld), np.get(fld)
            if ov != nv:
                diff.append({"id": pid, "field": fld, "from": ov, "to": nv})
    if before_configs is not None or after_configs is not None:
        old_r = _config_piece_rules(before_configs)
        new_r = _config_piece_rules(after_configs)
        for ptype in sorted(set(old_r) | set(new_r)):
            orule, nrule = old_r.get(ptype, {}), new_r.get(ptype, {})
            for fld in _RULE_FIELDS:
                ov, nv = orule.get(fld), nrule.get(fld)
                if fld in orule and fld in nrule and ov != nv:
                    diff.append({"scope": "rules", "id": ptype, "field": fld,
                                 "from": ov, "to": nv})
    return diff


# 兵种中文/英文别名 → 规范 type，用于把 summary 的「换象」与客观 diff 对账。
_TYPE_ALIASES = {
    "horse": ("horse", "马", "馬"),
    "cannon": ("cannon", "炮", "砲"),
    "chariot": ("chariot", "车", "車"),
    "elephant": ("elephant", "象", "相"),
    "advisor": ("advisor", "士", "仕"),
    "soldier": ("soldier", "兵", "卒"),
    "general": ("general", "将", "帅", "將", "帥"),
    "king": ("general",),
}


# 「声称换子」必须有变化语境；否则「象棋改造完成」里的「象」会被误当成换象。
# 含反向换子词（改回/换回/恢复/还原），否则「从马改回兵」这类如实汇报会被
# _claim_types 判为「无声称」→ D2 误报「客观有变化但 summary 未提（疑似误伤）」。
_CHANGE_WORDS = ("换成", "改为", "改成", "换回", "改回", "换子", "换兵种",
                 "恢复", "还原", "换", "变", "→", "变为")

# 兵种名后紧跟这些词 = 在讨论该兵种的走法/规则/状态，不是「换兵种」。
# P1-E 之后又抓到两类确定性误报（维度4 指令A/B）：
#   「红方马走法恢复为正常日字」→「恢复」命中，实为走法恢复；
#   「红马过河状态不变」→「不变」里的「变」命中，语义恰好相反。
# 这里只在**紧跟**兵种名（允许一个「的」）时排除，避免误伤真换子汇报
# （「兵改成马」「从马改回兵」）；「马与其它棋子」不会被排除（隔太远）。
_RULE_CONTEXT_AFTER = ("走法", "走子", "过河", "位置", "状态", "能力",
                       "规则", "布局", "将死", "将军")


def _is_rule_context(text: str, pos: int, alias_len: int) -> bool:
    """兵种名后紧跟走法/规则描述词 → True（非换兵种声明）。"""
    after = text[pos + alias_len: pos + alias_len + 6]
    if after.startswith("的"):
        after = after[1:]
    return after.startswith(_RULE_CONTEXT_AFTER)


def _claim_types(summary: str) -> set:
    """summary 里**声称换兵种**的兵种（规范 type 集合）。

    只有出现在变化词附近的兵种名才算数 —— 避免「象棋 / 将士 / 即将」这类
    非换子语境里同形字造成的误报（否则几乎每条 summary 都会被判成换象）。
    兵种名后紧跟走法/规则/状态描述词时视为讨论规则而非换兵种，跳过。
    """
    text = str(summary or "")
    claimed: set = set()
    for canon, aliases in _TYPE_ALIASES.items():
        for a in aliases:
            idx = 0
            while True:
                pos = text.find(a, idx)
                if pos < 0:
                    break
                if not _is_rule_context(text, pos, len(a)):
                    window = text[max(0, pos - 8): pos + len(a) + 8]
                    if any(cw in window for cw in _CHANGE_WORDS):
                        claimed.add(canon)
                        break
                idx = pos + len(a)
    return claimed


def _diff_types(diff: List[Dict[str, Any]]) -> set:
    """客观 diff 里真正发生 type/name 变化的兵种（规范 type 集合）。"""
    out = set()
    for d in diff or []:
        if d.get("field") not in ("type", "name"):
            continue
        for raw in (d.get("from"), d.get("to")):
            if not isinstance(raw, str):
                continue
            for canon, aliases in _TYPE_ALIASES.items():
                if any(raw == a for a in aliases):
                    out.add(canon)
                    break
    return out


def summary_diff_mismatch(summary: str, diff: List[Dict[str, Any]]) -> Optional[str]:
    """AI 自述与客观 diff 的偏差描述；无偏差返回 None。只用于 warn，不拦截。"""
    claimed = _claim_types(summary)
    actual = _diff_types(diff)
    # 没有换子声明也没有客观换子 → 无可对账，别误报
    if not claimed and not actual:
        return None
    ghost = sorted(claimed - actual)   # 声称换了，客观没发生
    silent = sorted(actual - claimed)  # 客观换了，summary 没提（疑似误伤）
    if not ghost and not silent:
        return None
    zh = {"horse": "马", "cannon": "炮", "chariot": "车", "elephant": "象",
          "advisor": "士", "soldier": "兵/卒", "general": "将/帅"}
    bits = []
    if ghost:
        bits.append("summary 声称换了「" + "、".join(zh.get(t, t) for t in ghost)
                    + "」但客观 diff 无此变化")
    if silent:
        bits.append("客观 diff 有「" + "、".join(zh.get(t, t) for t in silent)
                    + "」的变化但 summary 未提（疑似误伤）")
    return "；".join(bits)


def _live_state_snapshot(session) -> Dict[str, Any]:
    """取当前活局 state 的深拷贝，供 agent.tools.get_state 的 live 模式读取。

    只做只读快照，绝不改动 session.state；深拷贝避免工具侧误写污染活局。
    失败时返回空 dict，由工具侧回退到磁盘权威 state。
    """
    try:
        return copy.deepcopy(session.state) or {}
    except Exception:
        return {}


def _opening_sig(session) -> Dict[str, int]:
    """当前进程内的引擎，开局每种棋子有多少走法（与自检同口径）。"""
    try:
        eng = session.engine
        st = eng.new_state()
        id2type = {p.get("id"): p.get("type") for p in st.get("pieces", [])}
        out: Dict[str, int] = {}
        for side in ("red", "black"):
            for a in eng.legal_actions(st, side=side):
                t = id2type.get(a.get("piece_id"))
                if t:
                    out[t] = out.get(t, 0) + 1
        return out
    except Exception:
        return {}


def _expected_types_by_id(session) -> Dict[str, str]:
    """当前 active 构建初始布局里「棋子 id → type」的期望表。"""
    try:
        pieces = ((session.configs or {}).get("initial_board_state") or {}).get("pieces") or []
    except Exception:
        return {}
    return {p.get("id"): p.get("type") for p in pieces
            if isinstance(p, dict) and p.get("id") and p.get("type")}


def _sync_live_types(session) -> List[str]:
    """按 id 把活局 type 对齐到 active 初始布局；**只改 type/name，不搬位置**。

    基线污染兜底（2026-11-11 /chess1 实案）：create_build 以历史构建为基线，
    若那个构建的 initial 已经换过 type，build 间 diff 为空 →
    touches_initial_layout()=false → adopt_initial_layout() 根本不会被调用，
    活局永远停在旧 type。所以判据必须是「活局 vs active 期望」，不是
    「build vs build」。

    为何按 id 比 type 安全：正常对局中吃子/走动只改 is_alive/position，
    **不改 type**（棋子 id 也稳定），所以 type 差异是换子指令的可靠信号。
    阵亡棋子也一并对齐（不影响棋谱/回合/胜负，也不回魂）。
    """
    try:
        init_pieces = ((session.configs or {}).get("initial_board_state") or {}).get("pieces") or []
    except Exception:
        init_pieces = []
    tpl_by_id = {p.get("id"): p for p in init_pieces
                 if isinstance(p, dict) and p.get("id")}
    changed: List[str] = []
    for p in (session.state or {}).get("pieces") or []:
        if not isinstance(p, dict):
            continue
        tpl = tpl_by_id.get(p.get("id"))
        want = (tpl or {}).get("type")
        if not want or want == p.get("type"):
            continue
        p["type"] = want
        # name 取新布局快照；随后 sync_piece_labels 会按新 type 从
        # pieces_<side>.json 取回 label，显示与走法一起生效。
        if tpl.get("name"):
            p["name"] = tpl["name"]
        changed.append(str(p.get("id")))
    if changed:
        try:
            session.sync_piece_labels(session.state)
        except Exception:
            pass
        session.save()          # 落盘 + 自增 rev，前端轮询可见
    return changed


def _live_type_drift(session) -> List[str]:
    """按 id 直接比对 active 期望 type 与活局 type，返回未对齐的 type 列表。

    与 live_type_mismatch 的「发布前后增量」口径互补：基线污染下 build 间
    无增量，只有这条能抓到「活局仍是旧兵种」。仅用于告警，不回滚。
    """
    expected = _expected_types_by_id(session)
    drift = set()
    for p in (session.state or {}).get("pieces") or []:
        if not isinstance(p, dict):
            continue
        want = expected.get(p.get("id"))
        if want and want != p.get("type"):
            drift.add(str(want))
    return sorted(drift)


def _pick_game(build: Build, current: str) -> str:
    """若 Agent 新建了棋种但没显式切换，保持当前棋种，避免误切。"""
    return current


AGENT = AgentRuntime()


# ── 核心代码热替换（Agent 改了 core/ main.py 等才走这里） ──



def _session_shape(session) -> Dict[str, Any]:
    """当前 session 引擎的「棋种结构摘要」（hot_publish 判是否换了棋种形态用）。

    只读：从 new_state() 取 board 宽高 / 先手 / setup 棋子类型，从引擎取
    interaction / 声明棋子类型（rules.pieces 键）/ 开局可行动方
    （actable_sides(new_state)）。任何字段拿不到都退化为 0/空（由
    _shape_change_diff 做「信息不全不重置」兜底）。
    """
    out: Dict[str, Any] = {"width": 0, "height": 0, "interaction": "",
                           "sides": [], "types": [], "first": ""}
    try:
        eng = getattr(session, "engine", None)
    except Exception:
        eng = None
    if eng is None:
        return out
    try:
        st = eng.new_state() or {}
    except Exception:
        st = {}
    if not isinstance(st, dict):
        st = {}
    board = st.get("board") if isinstance(st.get("board"), dict) else {}
    try:
        geom = (((getattr(session, "configs", None) or {}).get("board") or {})
                .get("geometry") or {})
    except Exception:
        geom = {}
    try:
        out["width"] = int(board.get("width") or geom.get("width")
                           or st.get("width") or 0)
        out["height"] = int(board.get("height") or geom.get("height")
                            or st.get("height") or 0)
    except Exception:
        out["width"] = out["height"] = 0
    try:
        inter = str(getattr(eng, "interaction", "") or "")
    except Exception:
        inter = ""
    if not inter:
        try:
            inter = str((session.meta() or {}).get("interaction") or "")
        except Exception:
            inter = ""
    out["interaction"] = inter
    sides: List[str] = []
    try:
        fn = getattr(eng, "actable_sides", None)
        if fn is not None:
            sides = [s for s in (fn(st) or []) if isinstance(s, str) and s]
    except Exception:
        sides = []
    if not sides:
        cur = st.get("current_turn")
        sides = [cur] if isinstance(cur, str) and cur else []
    out["sides"] = sorted(set(sides))
    declared: List[str] = []
    try:
        pdef = getattr(getattr(eng, "rules", None), "pieces", None)
        if isinstance(pdef, dict):
            declared = [str(k) for k in pdef.keys()]
    except Exception:
        declared = []
    setup_types = [str(p.get("type")) for p in (st.get("pieces") or [])
                   if isinstance(p, dict) and p.get("type")]
    out["types"] = sorted({t for t in (declared + setup_types) if t})
    cur = st.get("current_turn")
    out["first"] = str(cur) if isinstance(cur, str) else ""
    return out


def _shape_change_diff(old: Dict[str, Any], new: Dict[str, Any]) -> List[str]:
    """old/new 结构摘要的差异描述；无差异 / 信息不全（无法判定）返回 []。"""
    if not old or not new:
        return []
    if not (old.get("width") and new.get("width") and old.get("height")
            and new.get("height") and old.get("interaction")
            and new.get("interaction") and old.get("first") and new.get("first")):
        return []
    diffs: List[str] = []
    if (old.get("width"), old.get("height")) != (new.get("width"), new.get("height")):
        diffs.append("棋盘 %sx%s→%sx%s" % (old.get("width"), old.get("height"),
                                           new.get("width"), new.get("height")))
    if old.get("interaction") != new.get("interaction"):
        diffs.append("交互 %s→%s" % (old.get("interaction"), new.get("interaction")))
    if list(old.get("sides") or []) != list(new.get("sides") or []):
        diffs.append("可行动方 %s→%s" % ("/".join(old.get("sides") or []) or "-",
                                       "/".join(new.get("sides") or []) or "-"))
    if list(old.get("types") or []) != list(new.get("types") or []):
        diffs.append("棋子类型 %s→%s" % (",".join(old.get("types") or []) or "-",
                                       ",".join(new.get("types") or []) or "-"))
    if old.get("first") != new.get("first"):
        diffs.append("先手 %s→%s" % (old.get("first"), new.get("first")))
    return diffs


def hot_publish(session, rules_changed: bool, layout_changed: bool,
                emit) -> Dict[str, Any]:
    """发布编排（模块级，可独立测试）。

    2026-11-07 架构决策（ENG-P0-032 V4.1.1 补充「换棋种形态」例外）：
    重开对局原则上只允许「某方胜利 / 玩家手动」两条途径（main.py 的
    /api/restart、/api/reset_configs、/api/rpg/reset_battle），Agent 发布走这里。
      · 同棋种形态（old_shape == new_shape）→ 照旧热并入：session.reload(full=False)
        后 hot_merge 只补结构性差异（摆子/规则/名字/兵种对齐），绝不拉回玩家已走
        动的棋子；另加兜底：空局（move_history 为空）且 current_turn 与先手不一致时
        校正回先手。
      · 换棋种形态（棋盘宽高 / interaction / 开局可行动方 / 棋子类型集合 / 先手
        任一变化）→ hot_merge 的 protected 会保留旧 current_turn（QA-LIVE-009 C3：
        五子棋 first=black 活局切斗兽棋 first=red 后红方被拒「本回合由 AI 接管中」、
        AI 抢走第 1 手），因此直接 session.reset() 切到新棋种开局，
        merged["reset"]=True 并 emit info。**不清上下文笔记**（笔记只在
        /api/restart 与回滚时清；这里是发布兼容重置）。
    """
    old_shape = _session_shape(session)
    session.reload(full=False)
    new_shape = _session_shape(session)
    shape_diff = _shape_change_diff(old_shape, new_shape)
    if shape_diff:
        session.reset()
        emit("info", "棋种结构已改变（" + "，".join(shape_diff)
             + "），活局已切换为新棋种开局（上下文笔记保留）")
        return {"ok": True, "reset": True, "shape_changed": shape_diff,
                "old_shape": old_shape, "new_shape": new_shape,
                "layout": {"ok": True, "noop": False, "reset": True, "reason": ""},
                "config": {"ok": True, "added": [], "updated": [],
                           "protected": []}}

    merged = session.hot_merge(layout_changed=layout_changed,
                               rules_changed=rules_changed)
    merged["reset"] = False
    # V4.1.1 兜底：同形态空局（还没走过任何一步）若回合与先手不一致，校正回先手，
    # 避免开局先手残留锁死人类（C3 同源问题的轻量兜底）。
    try:
        st = session.state if isinstance(session.state, dict) else {}
        new_first = str(new_shape.get("first") or "")
        if (new_first and not (st.get("move_history") or [])
                and st.get("current_turn") != new_first):
            old_turn = st.get("current_turn")
            st["current_turn"] = new_first
            ts = st.get("turn_steps")
            if isinstance(ts, dict) and ts.get("side") != new_first:
                ts["side"] = new_first
                ts["used"] = 0
            try:
                session._write_state(st)
            except Exception:
                pass
            session.state_rev = getattr(session, "state_rev", 0) + 1
            emit("info", "活局尚未开局且回合与先手不一致，已校正 current_turn %s→%s"
                 % (old_turn, new_first))
    except Exception:
        pass
    lay = merged.get("layout") or {}
    cfg = merged.get("config") or {}

    # 基线污染兜底：build 间 diff 为空（layout_changed=False）时，活局仍可能
    # 停在旧 type。按「活局 vs active 期望」再对齐一次 type（不搬位置、不重开）。
    type_synced = _sync_live_types(session)
    if type_synced:
        emit("info", "活局有 %d 枚棋子兵种与当前配置不一致，已按 active 期望同步"
             "（只改 type/name，棋谱、回合、位置与胜负保留）" % len(type_synced))

    if layout_changed and not lay.get("ok"):
        emit("warn", "初始布局有变动但未能全量并入（%s），当前对局已原样保留"
             % (lay.get("reason") or "未知原因"))
    elif layout_changed and lay.get("noop"):
        emit("info", "初始布局无摆子差异，已热并入当前对局（棋谱与回合保留）")
    elif layout_changed:
        bits = []
        if lay.get("added"):
            bits.append(f"新增 {lay['added']} 枚")
        if lay.get("removed"):
            bits.append(f"撤掉 {lay['removed']} 枚")
        if lay.get("moved"):
            bits.append(f"{lay['moved']} 枚原位置被占、已就近安放")
        if lay.get("repositioned"):
            bits.append(f"{lay['repositioned']} 枚棋子已换位（对局中立即生效）")
        if lay.get("type_changed"):
            bits.append(f"{lay['type_changed']} 枚棋子已换兵种（走法与显示立即生效）")
        emit("info", "初始布局有变动，已并入当前对局（" + "、".join(bits)
             + "，其余棋子与棋谱保留）")
    if rules_changed:
        emit("info", "规则/配置有变动，已热并入当前对局"
                     "（棋谱、回合、棋子位置与胜负一律保留，不重开）")
    if cfg.get("added"):
        emit("info", "新版本引入的机制字段已并入当前对局："
             + "、".join(cfg["added"]))
    return merged


def _apply_core_changes(build: Build):
    """把 build 里的核心代码落到进程代码根（兼容旧发布链路）。

    正规构筑（每房独立代码根 + 发布脚本）铁律：
      - 平台代码基线由仓库 HEAD 经 release_build.py 同步，Agent 无权改写；
        WRITE_DENIED_PREFIXES 已封禁 main.py/run.py/core/agent。
      - 因此托管模式（CHESS_CODE_ROOT 已设置）下本函数**主动跳过**：
        代码根由发布脚本独占维护，绝不接受来自 build 的回写，避免把房间
        代码根写坏或与仓库基线漂移。tools/ 改动也走发布脚本，不在此回写。
    """
    if paths.MANAGED_CODE_ROOT:
        print("[agent] 正规构筑模式：跳过 _apply_core_changes（代码根由发布脚本管理）",
              flush=True)
        return

    # 兼容模式（未设 CHESS_CODE_ROOT，核心版单用户 / 旧多实例）：保留历史行为，
    # 目标改为 paths.APP_ROOT（此时 == 历史 APP_ROOT，逐字节兼容）。
    import shutil
    from pathlib import Path
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = paths.RUNTIME_DIR / "core_backup" / stamp
    try:
        for item in CORE_ITEMS:
            src = paths.APP_ROOT / item
            if src.exists():
                dst = backup / item
                if src.is_dir():
                    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
    except Exception as e:
        print(f"[agent] 核心备份失败: {e}", flush=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "runtime")
    for item in CORE_ITEMS:
        src = build.root / item
        if not src.exists():
            continue
        dst = paths.APP_ROOT / item
        try:
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)
            else:
                shutil.copy2(src, dst)
        except Exception as e:
            print(f"[agent] 核心代码同步失败 {item}: {e}", flush=True)



# ── V4.3.0 后台技能自进化（契约 §4.3）────────────────────────────────────
# 与 context_notes.schedule_write 同处触发、并行、非阻塞，**不在玩家等待路径**。
# 提炼用独立轻量 LLM 调用（复用 agent.llm.CLIENT），单调用 ≤20s；任何失败静默。
# 产物只有 evolved/ 候选 + EVOLVE_LOG.jsonl —— 绝不自动覆盖主库（人工审阅后采纳）。
_EVOLVE_TASKS: set = set()
_EVOLVE_TIMEOUT = 20.0

_EVOLVE_SYSTEM = """你是棋类改造系统的「技能提炼员」。根据一轮改造的结果，提炼一条**通用、
可复用、跨棋种**的小技巧给下一轮改造 Agent 参考。严格输出一个 JSON 对象，不要 Markdown
围栏、不要解释：
{"id":"kebab-case-id","name":"≤8字名称","tags":["标签1","标签2"],
 "when":"什么场景下用（≤30字）","body":"## 何时用\\n- 触发条件\\n\\n## 做法\\n1. 步骤\\n\\n## 反例/坑\\n- 常见错误",
 "reason":"为什么提炼这条（≤40字）","op":"ADD|EDIT|UPVOTE|DOWNVOTE"}
要求：body ≤120 行且 ≤4KB；只写「何时用 + 怎么做」，不是硬规则；不写死某个具体游戏名；
成功轨迹才提炼正向技巧，失败轨迹只写「反例」；没有值得提炼的就输出 {"op":"NONE"}。"""


def _redact_tool_log(tool_log: Any, limit: int = 12) -> str:
    """tool_log 摘要（脱敏：只留工具名 + ok + 截断的参数摘要，不含大段正文/结果）。"""
    out = []
    for item in list(tool_log or [])[-limit:]:
        if not isinstance(item, dict):
            continue
        out.append({"n": str(item.get("n") or "")[:60],
                    "ok": bool(item.get("ok")),
                    "a": str(item.get("a") or "")[:80]})
    try:
        return json.dumps(out, ensure_ascii=False)[:1200]
    except Exception:
        return ""


def _parse_evolve_json(raw: str) -> Dict[str, Any]:
    """从 LLM 输出里稳健抠出 JSON 对象（去围栏 / 取首个 { 到末个 }）；失败返回 {}。"""
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = "\n".join(ln for ln in txt.splitlines()
                        if not ln.strip().startswith("```")).strip()
    i, j = txt.find("{"), txt.rfind("}")
    if i < 0 or j <= i:
        return {}
    try:
        obj = json.loads(txt[i:j + 1])
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


async def _skill_evolve_task(job_id: str = "", summary: str = "",
                             objective_diff: str = "", validations: Any = None,
                             state: str = "", tool_log: Any = None,
                             on_log=None) -> None:
    """后台任务：轻量 LLM 提炼 → 纯函数收敛四操作 → 只写候选 + 日志。失败全静默。"""
    try:
        from agent import skills as sk
        from agent.llm import CLIENT
    except Exception:
        return
    try:
        compile_ok = True
        try:
            for rec in list(validations or []):
                if isinstance(rec, dict) and rec.get("tool") == "compile_rules" \
                        and rec.get("ok") is False:
                    compile_ok = False
        except Exception:
            pass
        user = ("本轮任务：" + str(summary or "")[:500] + "\n"
                + "客观变更：" + str(objective_diff or "")[:600] + "\n"
                + "校验摘要：" + str(validations or [])[:600] + "\n"
                + "job.state=" + str(state or "") + "，compile_ok=" + str(compile_ok) + "\n"
                + "工具摘要（脱敏）：" + _redact_tool_log(tool_log) + "\n"
                + "现有技能：" + ", ".join(s["id"] for s in sk.all_skills()[:40]))
        resp = await asyncio.wait_for(
            CLIENT.chat([
                {"role": "system", "content": _EVOLVE_SYSTEM},
                {"role": "user", "content": user},
            ], temperature=0.2, max_tokens=700),
            timeout=_EVOLVE_TIMEOUT)
        proposal = _parse_evolve_json((resp or {}).get("content") or "")
        if not proposal or str(proposal.get("op") or "ADD").upper() == "NONE":
            return
        proposal["op"] = str(proposal.get("op") or "ADD").upper()
        plan = sk.plan_evolution(proposal, sk.all_skills(),
                                 job_ok=(state == "done"), compile_ok=compile_ok)
        op = str(plan.get("op") or "NONE")
        if op == "NONE":
            return
        rec = {"ts": time.time(), "from_job": job_id, "op": op,
               "skill_id": plan.get("skill_id") or "", "reason": plan.get("reason") or ""}
        sk.append_evolve_log(rec)
        path = sk.write_candidate(plan)
        if on_log and path:
            try:
                on_log("skill_evolve", f"后台提炼候选技能（{op}，待人工审阅）",
                       f"{plan.get('skill_id')} ← {path}")
            except Exception:
                pass
    except asyncio.CancelledError:
        raise
    except Exception:
        return  # 自进化只是增益：超时 / 额度 / 解析 / 写入任何异常都不影响玩家


def schedule_skill_evolve(job_id: str = "", summary: str = "",
                          objective_diff: str = "", validations: Any = None,
                          state: str = "", tool_log: Any = None,
                          on_log=None) -> bool:
    """发布成功后调用：起一个不阻塞的后台任务做技能自进化。返回是否已排队。"""
    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_skill_evolve_task(
            job_id, summary=summary, objective_diff=objective_diff,
            validations=validations, state=state, tool_log=tool_log, on_log=on_log))
        _EVOLVE_TASKS.add(task)
        task.add_done_callback(_EVOLVE_TASKS.discard)
        return True
    except RuntimeError:
        try:
            import threading
            threading.Thread(target=lambda: asyncio.run(_skill_evolve_task(
                job_id, summary=summary, objective_diff=objective_diff,
                validations=validations, state=state, tool_log=tool_log,
                on_log=on_log)), daemon=True).start()
            return True
        except Exception:
            return False
    except Exception:
        return False


def _schedule_restart():
    """延迟重启；若玩家刚好又下了指令，等任务跑完再重启，避免把新任务杀掉。"""
    import asyncio as _aio

    def _try():
        if AGENT.state == "running":
            _aio.get_event_loop().call_later(2.0, _try)
        else:
            _restart_process()
    _aio.get_event_loop().call_later(1.2, _try)


def _restart_process():
    import os
    import sys
    print("[agent] 重启进程以加载核心改动", flush=True)
    try:
        os.execv(sys.executable, [sys.executable, str(paths.APP_ROOT / "run.py")])
    except Exception as e:
        print(f"[agent] 重启失败: {e}", flush=True)
