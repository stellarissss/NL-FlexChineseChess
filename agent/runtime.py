"""Agent 运行时：主理人 + 并行工人 + 构建发布 + 事件流。"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import time
import traceback
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from agent import prompts
from agent import context_notes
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
VALIDATE_LOOP_THRESHOLD = 4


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
#   1) 连续软阈值 SOFT_STREAK=10：返回体内追加 notice（提示立刻 validate→finish）；
#   2) 连续硬阈值 HARD_STREAK=40 或 单 job 总配额 TOTAL_QUOTA=60：软禁用 eval_rule
#      —— 直接返回 ok=false 的配额文案、不再实际求值（不再烧 CPU/步数）；
#      任何**非 eval_rule** 工具调用（编辑/patch/compile/validate…）或文件改动都会
#      清零「连续」计数（连续型软禁用随之解除），但「总配额」不重置（单 job 硬顶）；
#   3) 重复阈值 DUP_STREAK=3：同一 (expr+bindings+scope) 连续第 3 次起直接返回
#      {"ok": true, "duplicate": true, ...} 不再求值（同一表达式多算没有新信息）。
# 阈值取值理由：正常交付的 C2/C2b 用 4–5 次（有目的抽查）；10 次 = 2 倍正常量仍不打扰；
# 40 次已远超任何「少量关键抽查」；60 次总配额给「改一轮→再自测」留余量（一轮 10 次
# × 最多 6 轮），对 300 步 / 360s 预算都是可承受上限。
EVAL_RULE_SOFT_STREAK = 10
EVAL_RULE_HARD_STREAK = 40
EVAL_RULE_TOTAL_QUOTA = 60
EVAL_RULE_DUP_STREAK = 3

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
                        "（改完连续计数清零，但单 job 总配额 60 次不重置）。",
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


# ── 只读循环截停护栏（ENG-P0-030 / V4.1「反调用循环」）────────────────────
# 事故（2026-12 用户反馈）：前一天的测试里出现「循环只读」bug，大量浪费 LLM 额度
# （当天输入 107,250,888 tokens，缓存命中 105,639,040）—— 一个停在循环里的 job
# 每一步都要把累积的超长 messages 再送一遍。
# 已有 EvalRuleGovernor 只管 eval_rule（soft=10 / hard=40 / quota=60 / dup=3），
# 其余只读工具（read_file / grep / get_state / get_rules_section / list_primitives /
# list_files）任意循环没有任何护栏；而且它的 observe_other 对「任何非 eval_rule 调用」
# 都清零连续计数 —— 中间插一次 read_file 就把自测 streak 洗掉了（可绕过）。
# 护栏只「提示 / 软禁用 / 截停」，从不修改校验与发布语义。分四级（纯状态机，可单测）：
#
#   1) SOFT=24：连续只读达 24 → 只读结果附带精简 notice（劝收敛，**不阻断**）。
#   2) HARD=50：连续只读达 50 → 软禁用**所有**只读工具（之后的只读调用直接返回短
#      JSON，不再 dispatch、不回传大结果，省 CPU 也省 token）。推进类工具
#      （write_file/edit_file/patch_rules/patch_config/compile_rules/validate/finish/
#      spawn_workers/report…）**永远不被拦** → 不可能死锁。
#   3) DUP=3：同一「只读工具 + 规范化参数」在同一 epoch 内第 3 次起，直接返回上次缓存
#      的同一结果 + duplicate:true（不再 dispatch）。epoch 在任何非只读工具调用后
#      自增（合法重读不受影响）。eval_rule 的重复检测留在 EvalRuleGovernor（这里
#      跳过，避免同一件事报两遍），但仍计入连续只读计数。
#   4) ABORT=4：进入 hard 后，连续 4 个模型回合「整步只有只读调用」（整步无任何推进
#      动作）→ 主循环断出并终止 job（state=error、不发布、给出明确 abort 文案）。
#      NO_TOOL=3：连续 3 个模型回合不调任何工具且 validation 未通过 → 终止（空转的
#      另一种形态）；validation 已 ok 时保持既有「模型给出结论，自动交付」行为。
#
# 阈值依据（误报防护）：统计历史实机成功 job（live6/7/8/8b 共 24 个 done job）的工具
# 日志，**连续只读调用最大 21**（多数 ≤18）；故障 job 是 189–200 连 eval_rule。
# 所以 SOFT=24 高于实测峰值（不打扰正常回合），且 SOFT 不阻断；HARD=50 是实测峰值的
# ~2.4 倍，再叠「4 步整步只读」的二次确认、且一有推进动作立刻解除 —— 正常回合结构
# 根本到不了这两道闸。
LOOP_READONLY_SOFT = 24
LOOP_READONLY_HARD = 50
LOOP_DUP_LIMIT = 3
LOOP_ABORT_AFTER_BLOCKS = 4
LOOP_NO_TOOL_LIMIT = 3
LOOP_CACHE_MAX_ENTRIES = 100         # dup 结果缓存：最多 100 条
LOOP_CACHE_MAX_BYTES = 32 * 1024     # 单条 ≤32KB（更大的结果不缓存）
LOOP_CACHE_MAX_TOTAL = 256 * 1024    # 缓存总字节上限，FIFO 淘汰最旧
LOOP_KEYS_MAX = 500                  # 计数表上限（超出丢最旧，宁可漏判不误判）
LOOP_HINT_MAX = 2                    # 主循环向 messages 注入「收敛提示」的最大次数

LOOP_SOFT_NOTICE = ("只读已连续 {n} 次未推进（软阈值 {soft}）："
                    "请立即编辑或 validate()/finish()，不要继续读取。")
LOOP_HARD_MSG = ("只读探索已达上限（连续 {n} 次未推进，硬上限 {hard}）："
                 "请立即编辑（patch_rules/write_file）或 validate()/finish()；不要再读取文件。")
LOOP_DUP_NOTICE = "相同调用已返回过相同结果，请勿重复读取"
LOOP_HARD_USER_MSG = ("只读工具已达上限，禁止继续读取。请立即用 patch_rules/write_file 修改并 "
                      "validate()/finish()；若本轮无需修改，直接 finish() 汇报无变化。")
LOOP_SOFT_USER_MSG = ("你已连续 {n} 次只读未推进（软阈值 {soft}）。"
                      "请立即编辑或 validate()/finish()，不要再读文件。")
LOOP_ABORT_READONLY_MSG = ("检测到只读调用循环，已自动截停（连续只读 {n} 次未推进）；"
                           "本轮改动未发布，当前版本保持不变")
LOOP_ABORT_NO_TOOL_MSG = ("模型连续多轮未调用工具，已中止（无进展循环）；"
                          "本轮改动未发布，当前版本保持不变")

# ── V4.1.1（ENG-P0-032）：LoopGuard 覆盖写类失败循环 + 无校验空转 ──────────
# QA-LIVE-009 C2/C2b 暴露的两种「零误报但截停不住」的浪费形态：
#   · C2：validate 硬错后连发 151 次 patch_rules（path 为空、全部 ERROR）——
#     旧实现把「非只读调用」一律当推进（dispatch **之前** 就 on_progress 清零
#     streak），失败的写调用也把只读计数洗回 0 → 耗到 335s 时间预算。
#   · C2b：edit_file 103 次 + read_file 91 次交替「盲改—读回」，一直不
#     compile/validate → 同样耗到 337.9s。
# 对策（三层，仍保持零误报）：
#   1) 成败区分：写类工具（write_file/patch_rules/edit_file/patch_config/…）
#      只有**成功**（结果不以 ERROR/FAILED 开头）才算推进（on_progress）；
#      失败不清只读 streak、不 epoch++。检查类（compile_rules/validate/finish/
#      spawn_workers）调用即算「检查/推进」，清零只读 streak/阻塞步。
#   2) 重复失败短路 LOOP_FAIL_REPEAT=3：同一「工具+规范化参数」连续 3 次返回
#      相同失败签名（错误文本折叠空白），第 4 次起 before 直接短路（不再
#      dispatch），返回 blocked JSON；计数 repeat_blocked。任何成功推进 /
#      成功检查重置。被短路调用计入 blocked_steps，复用「连续 4 步无推进→
#      aborted」机制 → 最坏约 3 次失败 + 4 步拦截就终止。
#   3) 无校验空转 LOOP_STALE_SOFT=40 / LOOP_STALE_ABORT=56（**工具调用次数**，
#      不是 step）：自上次 compile_rules/validate/finish 起，其它任何工具调用
#      +1；三者之一的调用（无论成败）清零。达 40 注入一次提示（每 job 最多 1
#      次），达 56 置 aborted（abort 文案见 LOOP_ABORT_STALE_MSG）。
# 阈值依据（误报防护）：历史 24 个 done job 中「连续非 validate/compile/finish
# 调用」最大 24（live7 job 1797362656957）→ 40 约 1.7 倍、56 约 2.3 倍；重复
# 失败要求「同 key + 完全相同错误签名」连续 3 次，正常成功调用 / 换参数不触发。
LOOP_FAIL_REPEAT = 3
LOOP_STALE_SOFT = 40
LOOP_STALE_ABORT = 56
LOOP_FAIL_SIG_MAX = 400               # 失败签名截断（折叠空白后）
LOOP_FAIL_MSG_SIG_MAX = 160           # 短路错误文案里的签名摘要上限
# 检查类：调用即算「检查/推进」（清零只读 streak / 阻塞步），成败都算。
LOOP_CHECK_TOOLS = {"compile_rules", "validate", "finish", "spawn_workers"}
# 只有这三者的调用（无论成败）才清零 stale 计数（「距上次校验」的锚点）。
LOOP_STALE_RESET_TOOLS = {"compile_rules", "validate", "finish"}

LOOP_FAIL_REPEAT_MSG = ("同一调用已连续 {n} 次返回相同错误：{sig}；已拦截，"
                        "修改参数或换工具（例：write_file 重写整份 game.json）后再试")
LOOP_FAIL_REPEAT_HINT = ("不要再用相同参数调用同一工具。可改用 write_file 重写整份 "
                         "games/<game>/game.json 后 compile_rules()/validate()，"
                         "或修改参数/换工具后再试。")
LOOP_STALE_SOFT_MSG = ("距上次 compile_rules/validate 已连续 {n} 次工具调用未见校验，"
                       "疑似空转：请立即 compile_rules()→validate() 查看当前结果，"
                       "不要继续盲改")
LOOP_ABORT_STALE_MSG = ("长时间未重新校验（连续 {n} 次工具调用无 compile/validate），"
                        "疑似空转循环，已截停；本轮改动未发布，当前版本保持不变")
LOOP_ABORT_REPEAT_MSG = ("重复失败调用循环，已自动截停（连续 {n} 步调用被短路拦截、"
                         "无任何推进）；本轮改动未发布，当前版本保持不变")


def loop_fail_signature(result: Any) -> str:
    """失败结果文本 → 可比较签名（折叠空白 + 截断）；空结果返回 ''。"""
    r = result if isinstance(result, str) else str(result)
    return " ".join(r.split())[:LOOP_FAIL_SIG_MAX]


def loop_call_key(name: str, args: Optional[Dict[str, Any]] = None) -> str:
    """只读调用的规范化身份：工具名 + 键序无关 JSON 参数（不同参数不会误判重复）。"""
    a = args if isinstance(args, dict) else {}
    try:
        return f"{name}|" + json.dumps(a, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return f"{name}|" + repr(a)[:400]


class LoopGuard:
    """循环护栏（纯状态机：同步、无 await，适配并发只读 gather）。

    用法：
      · before(name, args) -> Optional[str]：**所有工具**调用前调用。非 None =
        拦下（直接用该字符串作工具结果，不再 dispatch）：重复失败短路（全部工具）、
        只读 hard 软禁用 / 同 epoch 重复只读短路（仅 READ_ONLY_TOOLS）；
      · after(name, args, result) -> str：只读工具（已 dispatch）后调用：记录 +
        可能附加 soft notice；
      · after_tool(name, args, result)：非只读工具（写类/检查类）dispatch 后调用：
        V4.1.1 成败区分 —— 失败只记失败签名（不清只读 streak / 不 epoch++），
        成功 on_progress；检查类调用即算「检查/推进」；
      · on_progress(name)：真正成功的推进/检查后调用 —— 清零连续计数 / dup 表 /
        失败表、epoch++、解除 hard，并标记本 step 有推进；
      · note_check(name)：检查类工具调用（即使失败）→ 清零只读 streak/阻塞步；
      · note_step(all_readonly, progressed=None)：每个「有工具调用」的模型回合收尾
        调用（progressed 缺省读 guard 自己记的「本 step 是否有成功推进」）；
      · note_no_tool(validation_ok)：无工具回合计数（validation ok 时不计数）；
      · should_abort() / abort_check() / abort_reason：主循环据此断出并终止 job。

    统计字段：readonly_streak / readonly_max_streak / readonly_total / dup_blocked /
    hard_blocked / soft_notices / blocked_steps / aborted / abort_reason /
    no_tool_streak / repeat_blocked / stale_calls / stale_aborted。
    """

    def __init__(self, soft: int = LOOP_READONLY_SOFT, hard: int = LOOP_READONLY_HARD,
                 dup: int = LOOP_DUP_LIMIT, abort_after: int = LOOP_ABORT_AFTER_BLOCKS,
                 no_tool_limit: int = LOOP_NO_TOOL_LIMIT,
                 fail_repeat: int = LOOP_FAIL_REPEAT,
                 stale_soft: int = LOOP_STALE_SOFT,
                 stale_abort: int = LOOP_STALE_ABORT):
        self.soft = max(1, int(soft))
        self.hard = max(self.soft + 1, int(hard))
        self.dup = max(2, int(dup))
        self.abort_after = max(1, int(abort_after))
        self.no_tool_limit = max(1, int(no_tool_limit))
        self.fail_repeat = max(2, int(fail_repeat))
        self.stale_soft = max(1, int(stale_soft))
        self.stale_abort = max(self.stale_soft + 1, int(stale_abort))
        self.reset()

    def reset(self):
        self.readonly_streak = 0        # 连续只读调用（自上次推进动作起）
        self.readonly_max_streak = 0    # 本 job 连续只读峰值
        self.readonly_total = 0         # 本 job 只读调用总次数（含被拦下的）
        self.dup_blocked = 0            # 重复只读被短路次数
        self.hard_blocked = 0           # hard 软禁用拦下的只读调用次数
        self.soft_notices = 0           # 附加 soft notice 的次数
        self.blocked_steps = 0          # 整步无推进且被拦（hard / 重复失败短路）的连续步数
        self.aborted = False
        self.abort_reason = ""
        self.no_tool_streak = 0         # 连续无工具回合数
        self.epoch = 0                  # 推进动作后自增（dup 计数按 epoch 隔离）
        self.last_action = ""           # 最近一次 before 判定："" / "hard" / "dup" / "repeat"
        self.last_notice = ""           # 最近一次 after 附的 soft notice
        self.last_warn = False          # 本次 after 是否跨越 soft 阈值（供 emit 一次）
        self._soft_warned = False
        self._counts: Dict[str, int] = {}
        self._cache: "OrderedDict[str, str]" = OrderedDict()
        self._cache_bytes = 0
        # V4.1.1：重复失败短路 + 无校验空转 + 步级状态
        self.repeat_blocked = 0         # 重复失败被短路次数
        self.stale_calls = 0            # 自上次 compile/validate/finish 起的工具调用数
        self.stale_aborted = False      # 是否因「无校验空转」截停
        self.stale_notice = ""          # 待注入的 stale 软提示（每 job 最多 1 次）
        self._fail_sig: Dict[str, str] = {}
        self._fail_count: Dict[str, int] = {}
        self._step_blocked = 0          # 当前 step 被护栏拦下的调用数（note_step 消费）
        self._step_progressed = False   # 当前 step 是否有成功的推进/检查（note_step 消费）
        self._stale_warned = False

    # ── 状态查询 ──
    def hard_active(self) -> bool:
        """连续只读是否已达硬上限（进入「软禁用只读」状态）。"""
        return self.readonly_streak >= self.hard

    def should_abort(self) -> bool:
        return bool(self.aborted)

    def abort_check(self) -> bool:
        """等价 should_abort()；供主循环以「检查」语义调用。"""
        return self.should_abort()

    # ── 拦截文案 ──
    def _hard_payload(self) -> str:
        n = self.readonly_streak
        return json.dumps({
            "ok": False, "blocked": True, "loop_guard": True,
            "error": LOOP_HARD_MSG.format(n=n, hard=self.hard),
            "readonly_streak": n, "hard_limit": self.hard,
            "hint": "推进类工具（patch_rules/write_file/edit_file/compile_rules/"
                    "validate/finish/spawn_workers）不受限制；改一次或 validate() 后"
                    "只读计数会清零。",
        }, ensure_ascii=False)

    def _dup_payload(self, key: str, n: int) -> str:
        cached = self._cache.get(key)
        if cached is None:
            # 结果过大 / 已被 FIFO 淘汰：仍然短路（不再 dispatch），但不带原文
            return json.dumps({
                "ok": True, "duplicate": True, "loop_guard": True,
                "notice": LOOP_DUP_NOTICE, "repeat": n,
                "hint": "该只读调用本轮内已重复 %d 次；请用已有结果推进（编辑 / validate / finish）。" % n,
            }, ensure_ascii=False)
        try:
            payload = json.loads(cached)
        except Exception:
            payload = None
        if isinstance(payload, dict):
            payload = dict(payload)
            payload["duplicate"] = True
            payload["loop_guard"] = True
            payload["notice"] = LOOP_DUP_NOTICE
            return json.dumps(payload, ensure_ascii=False, default=str)
        return json.dumps({
            "ok": True, "duplicate": True, "loop_guard": True,
            "notice": LOOP_DUP_NOTICE, "result": cached,
        }, ensure_ascii=False)

    def _repeat_payload(self, key: str, n: int) -> str:
        """V4.1.1 重复失败短路结果（对所有工具生效，不再 dispatch）。"""
        sig = self._fail_sig.get(key, "")
        short = sig[:LOOP_FAIL_MSG_SIG_MAX] + (
            "…" if len(sig) > LOOP_FAIL_MSG_SIG_MAX else "")
        return json.dumps({
            "ok": False, "blocked": True, "loop_guard": True,
            "error": LOOP_FAIL_REPEAT_MSG.format(n=n, sig=short),
            "repeat": n, "repeat_limit": self.fail_repeat,
            "hint": LOOP_FAIL_REPEAT_HINT,
        }, ensure_ascii=False)

    def _note_stale(self, name: str) -> None:
        """V4.1.1 无校验空转计数：只有 compile_rules/validate/finish 清零，其它调用 +1。"""
        if name in LOOP_STALE_RESET_TOOLS:
            self.stale_calls = 0
            return
        self.stale_calls += 1
        if self.stale_calls >= self.stale_soft and not self._stale_warned:
            self._stale_warned = True
            self.stale_notice = LOOP_STALE_SOFT_MSG.format(n=self.stale_calls)
        if self.stale_calls >= self.stale_abort and not self.aborted:
            self.stale_aborted = True
            self.aborted = True
            if not self.abort_reason:
                self.abort_reason = LOOP_ABORT_STALE_MSG.format(n=self.stale_calls)

    def take_stale_notice(self) -> str:
        """取出待注入的「长时间未校验」提示（取一次清空；每 job 最多 1 次）。"""
        n = self.stale_notice
        self.stale_notice = ""
        return n

    def _attach_notice(self, result: Any, notice: str) -> Any:
        """把软阈值 notice 附到只读结果上（JSON 加 notice 键，纯文本追加一行）。"""
        if isinstance(result, str):
            try:
                payload = json.loads(result)
            except Exception:
                payload = None
            if isinstance(payload, dict):
                payload = dict(payload)
                old = str(payload.get("notice") or "")
                # 已有别的护栏 notice（如 eval_rule 自测提示）→ 合并而不是覆盖
                payload["notice"] = (notice if (not old or notice in old)
                                     else (old + " | " + notice)[:400])
                payload["readonly_streak"] = self.readonly_streak
                return json.dumps(payload, ensure_ascii=False, default=str)
            return str(result) + "\n[loop_guard] " + notice
        return result

    def _remember(self, name: str, args: Optional[Dict[str, Any]], result: str) -> None:
        """缓存第一次的只读结果（供 dup 短路复用）。eval_rule 交给 EvalRuleGovernor。"""
        if name == "eval_rule":
            return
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
    def before(self, name: str, args: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """所有工具调用前调用。返回非 None = 拦下（直接用该字符串作工具结果）。

        V4.1.1：
          · 重复失败短路对**所有工具**生效：同一「工具+规范化参数」连续
            LOOP_FAIL_REPEAT 次返回相同失败签名，第 4 次起直接短路；
          · 只读工具再做 hard 软禁用 / 同 epoch 重复调用短路（V4.1 原逻辑）；
          · 写类 / 检查类工具**永远不因只读计数被拦**（不死锁）。
        """
        self.last_action = ""
        key = loop_call_key(name, args)
        n_fail = self._fail_count.get(key, 0)
        if n_fail >= self.fail_repeat:
            self.repeat_blocked += 1
            self._step_blocked += 1
            self.last_action = "repeat"
            return self._repeat_payload(key, n_fail)
        if name not in READ_ONLY_TOOLS:
            self._note_stale(name)
            return None
        was_hard = self.hard_active()
        # 被拦下的尝试同样是「又在读」：连续计数照常累加（abort 文案要用它）
        self.readonly_streak += 1
        self.readonly_total += 1
        if self.readonly_streak > self.readonly_max_streak:
            self.readonly_max_streak = self.readonly_streak
        if was_hard:
            # 第 50 次仍放行，第 51 次起被软禁用（「之后的只读调用」）
            self.hard_blocked += 1
            self._step_blocked += 1
            self.last_action = "hard"
            return self._hard_payload()
        if name != "eval_rule":
            n = self._counts.get(key, 0) + 1
            self._counts[key] = n
            while len(self._counts) > LOOP_KEYS_MAX:
                self._counts.pop(next(iter(self._counts)))
            if n >= self.dup:
                self.dup_blocked += 1
                self._step_blocked += 1
                self.last_action = "dup"
                return self._dup_payload(key, n)
        self._note_stale(name)
        return None

    def after(self, name: str, args: Optional[Dict[str, Any]] = None,
              result: Any = "") -> Any:
        """只读调用（已 dispatch）后调用：缓存结果 + 软阈值 notice。"""
        self.last_notice = ""
        self.last_warn = False
        if name not in READ_ONLY_TOOLS:
            return result
        self._remember(name, args, result)
        if self.readonly_streak >= self.soft:
            self.soft_notices += 1
            self.last_notice = LOOP_SOFT_NOTICE.format(
                n=self.readonly_streak, soft=self.soft)
            if not self._soft_warned:
                self._soft_warned = True
                self.last_warn = True
            return self._attach_notice(result, self.last_notice)
        return result

    def note_check(self, name: str = "") -> None:
        """检查类工具（compile_rules/validate/finish/spawn_workers）调用后调用。

        V4.1.1：检查类「调用即算检查/推进」（成败都算）→ 清零只读 streak /
        阻塞步 / 无工具计数、清 dup 表并 epoch++；但**不**清失败重复计数
        （失败检查不算成功推进，见 after_tool / on_progress）。
        """
        self.readonly_streak = 0
        self.blocked_steps = 0
        self.no_tool_streak = 0
        self._soft_warned = False
        self._counts.clear()
        self._cache.clear()
        self._cache_bytes = 0
        self.epoch += 1
        self.last_action = ""
        self.last_notice = ""
        self._step_progressed = True

    def on_progress(self, name: str = "") -> None:
        """推进类（写类成功 / 检查类成功）工具后调用：清零连续计数 / dup 表 /
        失败表、epoch++、解除 hard，并标记本 step 有真正推进。"""
        self.readonly_streak = 0
        self.blocked_steps = 0
        self.no_tool_streak = 0
        self._soft_warned = False
        self._counts.clear()
        self._cache.clear()
        self._cache_bytes = 0
        self._fail_sig.clear()
        self._fail_count.clear()
        self.epoch += 1
        self.last_action = ""
        self.last_notice = ""
        self._step_progressed = True

    def after_tool(self, name: str, args: Optional[Dict[str, Any]],
                   result: Any = "") -> None:
        """非只读工具（写类 / 检查类）**dispatch 之后**调用（V4.1.1 成败区分）。

        结果以 ERROR / FAILED 开头 = 失败（未推进）：
          · 记录「同 key + 同错误签名」的连续次数（供 before 短路）；
          · 不清只读 streak、不 epoch++；检查类仍按「检查」清零只读 streak。
        成功：清掉该 key 的失败计数并 on_progress（清零 / epoch++ / 清失败表）。
        """
        r = result if isinstance(result, str) else str(result)
        failed = r.startswith("ERROR") or r.startswith("FAILED")
        key = loop_call_key(name, args or {})
        if failed:
            sig = loop_fail_signature(r)
            if self._fail_sig.get(key) == sig:
                self._fail_count[key] = self._fail_count.get(key, 0) + 1
            else:
                self._fail_sig[key] = sig
                self._fail_count[key] = 1
            while len(self._fail_count) > LOOP_KEYS_MAX:
                k0 = next(iter(self._fail_count))
                self._fail_count.pop(k0, None)
                self._fail_sig.pop(k0, None)
            if name in LOOP_CHECK_TOOLS:
                self.note_check(name)
            return
        self._fail_sig.pop(key, None)
        self._fail_count.pop(key, None)
        # 成功推进（写类成功 / 检查类成功）：全量推进语义（含清失败表、epoch++）
        self.on_progress(name)

    # ── 步/回合统计 ──
    def note_step(self, all_readonly: bool = False, progressed: Optional[bool] = None) -> int:
        """每个「有工具调用」的模型回合收尾调用，返回当前 blocked_steps。

        V4.1.1：
          · progressed=True（本 step 有成功的推进 / 检查；缺省读 guard 自己记的
            标志，见 on_progress / note_check）→ 连续阻塞步清零；
          · 否则只有「已进入只读 hard」或「本 step 有调用被护栏短路（hard/dup/
            repeat）」才计一个阻塞步；任何推进动作/检查的回合立刻清零（防误报）。
        """
        self.no_tool_streak = 0
        blocked_this_step = self._step_blocked > 0
        self._step_blocked = 0
        if progressed is None:
            progressed = self._step_progressed
        self._step_progressed = False
        if progressed:
            self.blocked_steps = 0
            return self.blocked_steps
        if not (self.hard_active() or blocked_this_step):
            return self.blocked_steps
        self.blocked_steps += 1
        if self.blocked_steps >= self.abort_after:
            self.aborted = True
            if not self.abort_reason:
                if self.hard_active():
                    self.abort_reason = LOOP_ABORT_READONLY_MSG.format(
                        n=self.readonly_streak)
                else:
                    self.abort_reason = LOOP_ABORT_REPEAT_MSG.format(
                        n=self.blocked_steps)
        return self.blocked_steps

    def note_no_tool(self, validation_ok: bool = False) -> bool:
        """一个「不调任何工具」的模型回合。返回 True = 应中止（空转循环）。

        validation 已 ok 时保持既有「模型给出结论，自动交付」行为，不计数也不中止。
        """
        if validation_ok:
            self.no_tool_streak = 0
            return False
        self.no_tool_streak += 1
        if self.no_tool_streak >= self.no_tool_limit:
            self.aborted = True
            if not self.abort_reason:
                self.abort_reason = LOOP_ABORT_NO_TOOL_MSG
            return True
        return False

    def snapshot(self) -> Dict[str, Any]:
        """可观测性快照（persist / _job_brief 用，字段固定且都很小）。"""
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
            # V4.1.1：写类失败循环 / 无校验空转
            "repeat_blocked": self.repeat_blocked,
            "stale_calls": self.stale_calls,
            "stale_aborted": self.stale_aborted,
        }


class PublishError(RuntimeError):
    """发布后自检不通过 —— 已自动回滚，需要 Agent 继续修。"""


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
        remaining = max(0, HARD_BUDGET - elapsed) if self.state == "running" else 0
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
        except Exception:
            pass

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
                "repeat_blocked", "stale_calls", "stale_aborted")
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
        self.emit("start", f"收到指令：{command}")

        self.task = asyncio.create_task(self._run(command, session))
        return {"success": True, "type": "started", "job_id": self.job_id,
                "budget": HARD_BUDGET}

    def cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
            self.state = "cancelled"
            self.emit("error", "已取消")

    # ── 主流程 ──
    async def _run(self, command: str, session):
        t0 = time.time()
        try:
            base = session.build_dir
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
            breaker = ValidateLoopBreaker()  # validate 死结软熔断（每个 job 独立计数）
            # ENG-P0-030（V4.1 反调用循环）：只读循环护栏的 job 级计数
            loop_guard = self._loop_guard
            soft_hints = 0          # soft 提示注入次数（每个 job 最多 LOOP_HINT_MAX 次）
            soft_last_streak = 0    # 上次 soft 注入时的连续只读次数（第二次要再涨 10 次）
            hard_hints = 0          # hard 提示注入次数（同上限，避免反复撑大上下文）

            for step in range(MAX_ORCH_STEPS):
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
                    # ENG-P0-030：连续多轮不调工具 + validation 未通过 = 空转循环。
                    # （validation 已 ok 时上面已按旧行为自动交付，不受此限制。）
                    if loop_guard.note_no_tool(validation_ok=False):
                        self.emit("warn", "模型连续多轮未调用工具，中止本轮",
                                  f"连续 {loop_guard.no_tool_streak} 轮无工具调用且校验未通过")
                        break
                    messages.append({"role": "user", "content":
                                     "不要只解释。请立即用工具实施改动，然后 validate() 并 finish()。"})
                    continue

                hard_before = loop_guard.hard_blocked
                repeat_before = loop_guard.repeat_blocked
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
                        if ctx.finished:
                            break

                # ── ENG-P0-030：只读循环护栏（步统计 / 收敛提示 / 截停判定）──
                all_ro = all(c["name"] in READ_ONLY_TOOLS for c in calls)
                # hard 软禁用：本步被拦下的只读调用 → 每个 step 只追加一条提示
                blocked_now = loop_guard.hard_blocked - hard_before
                if blocked_now > 0 and hard_hints < LOOP_HINT_MAX and not ctx.finished:
                    hard_hints += 1
                    messages.append({"role": "user", "content": LOOP_HARD_USER_MSG})
                    self.emit("warn",
                              f"只读循环硬上限：本步拦下 {blocked_now} 次只读调用"
                              f"（连续 {loop_guard.readonly_streak} 次未推进）",
                              LOOP_HARD_USER_MSG[:160])
                # V4.1.1：重复失败短路（写类/检查类同错第 4 次起直接拦截）→ emit 留痕
                repeat_now = loop_guard.repeat_blocked - repeat_before
                if repeat_now > 0:
                    self.emit("warn", f"重复失败护栏短路 {repeat_now} 次调用",
                              "同一调用连续返回相同错误（第 %d 次起拦截）；"
                              "改参数或 write_file 重写整份 game.json"
                              % loop_guard.fail_repeat)
                # V4.1.1：无校验空转软提示（每 job 最多 1 次）
                stale_tip = loop_guard.take_stale_notice()
                if stale_tip and not ctx.finished:
                    self.emit("warn", "长时间未校验，疑似空转", stale_tip[:160])
                    messages.append({"role": "user", "content": stale_tip})
                # soft 提示：每个 job 最多注入 2 次（第二次要连续数再涨 10），别撑大上下文
                if (all_ro and not ctx.finished
                        and loop_guard.readonly_streak >= loop_guard.soft
                        and not loop_guard.hard_active()
                        and soft_hints < LOOP_HINT_MAX
                        and (soft_hints == 0
                             or loop_guard.readonly_streak >= soft_last_streak + 10)):
                    soft_hints += 1
                    soft_last_streak = loop_guard.readonly_streak
                    tip = LOOP_SOFT_USER_MSG.format(
                        n=loop_guard.readonly_streak, soft=loop_guard.soft)
                    messages.append({"role": "user", "content": tip})
                    self.emit("warn",
                              f"只读探索连续 {loop_guard.readonly_streak} 次未推进"
                              f"（软阈值 {loop_guard.soft}）", tip[:160])
                # V4.1.1：progressed 缺省由 guard 判定（本 step 是否出现成功推进/检查）
                loop_guard.note_step(all_readonly=all_ro)
                if loop_guard.should_abort():
                    if loop_guard.stale_aborted:
                        _wtxt = "长时间未校验，疑似空转，已自动截停"
                    elif loop_guard.hard_active():
                        _wtxt = "只读调用循环，已自动截停"
                    else:
                        _wtxt = "重复失败调用循环，已自动截停"
                    self.emit("warn", _wtxt, loop_guard.abort_reason[:200])
                    break

                # validate 死结软熔断：仅在本步真跑了 validate 时观测（避免把上一步
                # 残留的 self.validation 重复计数）；只注入引导，不硬拦 finish。
                if any(c["name"] == "validate" for c in calls) and not ctx.finished:
                    nudge = breaker.observe(self.validation)
                    if nudge:
                        self.emit("warn", f"校验死结预警（连续 {breaker.streak} 次）", nudge[:160])
                        messages.append({"role": "user", "content": nudge})

                # 预算护栏：长时间只读不写，强制推向实施
                if ctx.writes == 0 and step >= 3 and step % 2 == 1:
                    messages.append({"role": "user", "content":
                                     "停止继续探索。现在就动手：用 spawn_workers 并行派工，"
                                     "或直接 write_file 写文件。契约已在系统说明里，不需要再读。"})

            if not ctx.finished:
                # ENG-P0-030：循环截停优先于「预算耗尽」通用文案（两者都不是发布场景）
                if loop_guard.should_abort():
                    self.state = "error"
                    self.error = (loop_guard.abort_reason
                                  or LOOP_ABORT_READONLY_MSG.format(
                                      n=loop_guard.readonly_streak))
                    self.emit("error", "检测到循环，已自动截停（本轮未发布）", self.error)
                    self.finished_at = time.time()
                    return
                over_time = time.time() > self.deadline - RESERVE_FOR_DELIVERY
                reason = "时间预算用尽" if over_time else f"步数用尽（{MAX_ORCH_STEPS} 步）"
                # 默认不发布（ENG-P0-015）：步数/时间耗尽的「已交付当前进度」兜底发布
                # 曾把没做完的版本以 job=done 发到线上并写上下文笔记（QA-LIVE-002 C1：
                # 五子棋连五判胜未实现却「校验通过，已发布生效」）。现在一律不发布：
                # 不发 build / 不写笔记 / 不入回滚栈，当前版本保持不变，job 记 error。
                self.state = "error"
                self.error = (f"未能在预算内完成可交付的改动（{reason}；"
                              "本轮改动未发布，当前版本保持不变）")
                self.emit("error", "预算耗尽，本轮改动未发布", self.error)
                self.finished_at = time.time()
                return

            self.state = "done" if not self.error else "error"
            self.finished_at = time.time()
            self.emit("done", self.summary or "改造完成",
                      f"耗时 {self.finished_at - self.started_at:.1f}s")
        except asyncio.CancelledError:
            self.state = "cancelled"
            self.emit("error", "任务已取消")
        except Exception as e:
            traceback.print_exc()
            self.state = "error"
            self.error = f"{type(e).__name__}: {e}"
            self.emit("error", "执行失败", self.error)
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
        """工具分发的两道护栏（ENG-P0-030 / ENG-P0-032 V4.1.1）：

          · LoopGuard（跨全部工具）：重复失败短路（全部工具）/ 只读 hard 软禁用 /
            同 epoch 重复只读短路 / 写类失败不算推进 / 无校验空转；
          · EvalRuleGovernor（只管 eval_rule）：连续自测 / 单 job 总配额 / 重复表达式。

        推进类工具（write_file / patch_rules / edit_file / compile_rules / validate /
        finish / spawn_workers …）**永远不因只读计数被拦** → 不会死锁；但同一调用
        连续返回相同错误达 LOOP_FAIL_REPEAT 次后会被短路（改参数/换工具即可解开）。
        eval_guard / loop_guard 可显式传入（工人用各自独立实例，避免并发互相累加）；
        缺省用 self._eval_guard / self._loop_guard（兼容旧 2–3 参直调）。
        """
        lguard = loop_guard if loop_guard is not None else self._loop_guard
        eguard = eval_guard if eval_guard is not None else self._eval_guard
        args = args or {}

        # ① 所有工具的统一入口：重复失败短路（V4.1.1）+ 只读 hard/dup（仅只读）
        blocked = lguard.before(name, args)
        if blocked is not None:
            why = {"hard": "只读探索达硬上限", "dup": "重复只读调用",
                   "repeat": "重复失败调用"}.get(lguard.last_action, "循环护栏")
            self.emit("warn", f"循环护栏拦截（{why}）", blocked[:160])
            return blocked

        if name in READ_ONLY_TOOLS:
            # ② eval_rule 再走自测收敛护栏（顺序：先 LoopGuard 后 eval 配额）
            if name == "eval_rule":
                b2 = eguard.before(args)
                if b2 is not None:
                    why = ("重复表达式" if eguard.last_block == "duplicate"
                           else "自测配额用尽")
                    self.emit("warn", f"eval_rule 护栏拦截（{why}）", b2[:160])
                    return b2
                r = await dispatch(ctx, name, args)
                r = eguard.after(args, r)
                if eguard.last_notice:
                    self.emit("warn", f"eval_rule 连续自测 {eguard.streak} 次",
                              eguard.last_notice[:160])
                return lguard.after(name, args, r)
            r = await dispatch(ctx, name, args)
            r = lguard.after(name, args, r)
            if lguard.last_warn:
                self.emit("warn",
                          f"只读探索连续 {lguard.readonly_streak} 次未推进"
                          f"（软阈值 {lguard.soft}）", (lguard.last_notice or "")[:160])
            return r

        # ③ 写类 / 检查类：dispatch **之后** 再按成败判定（V4.1.1 成败区分）：
        #    · 写类失败（ERROR/FAILED）= 未推进：不清只读 streak / 不 epoch++，
        #      只累计「同 key 同错误」计数（供第 4 次起短路）；
        #    · 写类成功 = on_progress；检查类调用即算「检查/推进」；
        #    · EvalRuleGovernor.observe_other 仍只对非只读工具清零（旧语义）。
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
        sem = asyncio.Semaphore(MAX_WORKERS)

        async def one(t: Dict[str, Any]) -> Dict[str, Any]:
            async with sem:
                return await self._worker(t)

        results = await asyncio.gather(*[one(t) for t in tasks[:MAX_WORKERS]],
                                       return_exceptions=True)
        out = []
        for t, r in zip(tasks, results):
            if isinstance(r, Exception):
                out.append({"id": t.get("id"), "ok": False, "summary": f"{type(r).__name__}: {r}"})
            else:
                out.append(r)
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
                goal, files, task.get("context", ""), task.get("impacts", ""))},
        ]
        deadline = min(time.time() + 160, self.deadline - 12)
        # ENG-P0-030：工人**不共享**主理人的护栏 —— 4 个并发 worker 若共用一份计数会
        # 互相累加误伤（且主循环的 streak 会被工人调用污染）。各自独立实例。
        w_eval = EvalRuleGovernor()
        w_loop = LoopGuard()
        try:
            for step in range(MAX_WORKER_STEPS):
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
                # 工人侧循环截停判定（别让 worker 在只读/失败/空转循环里耗到 MAX_WORKER_STEPS）
                # V4.1.1：progressed 缺省由 guard 判定（写类成功 / 检查类才算推进）
                w_all_ro = all(c["name"] in READ_ONLY_TOOLS for c in calls)
                w_stale = w_loop.take_stale_notice()
                if w_stale:
                    self.emit("warn", f"工人 {wid} 长时间未校验", w_stale[:160])
                    messages.append({"role": "user", "content": w_stale})
                w_loop.note_step(all_readonly=w_all_ro)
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
        if not res.get("ok"):
            ctx.finished = False
            env_errs, build_errs = classify_validation_errors(res.get("errors") or [])
            if env_errs and not build_errs:
                return ("FAILED: 校验失败，但全部是环境/门禁类错误（非构建缺陷）：\n"
                        + "\n".join(f"- {e}" for e in env_errs)
                        + "\n禁止为此修改 main.py / core/ 门禁代码；平台已隔离校验子进程。"
                          "请勿改代码绕过，由人工处理。")
            return "FAILED: 校验未通过，先修复：\n" + "\n".join(f"- {e}" for e in res.get("errors") or [])
        target = ctx.summary or "已按要求完成改造"
        try:
            await self._publish(session, target)
        except PublishError as e:
            ctx.finished = False
            return f"FAILED: {e}"
        if fast:
            msg = "OK 已发布（快速通道：仅字段值替换，规则自检已通过）"
            if res.get("warnings"):
                msg += "\n⚠ 校验告警（请确认与本次改动无关或为有意设计）：\n" + "\n".join(
                    f"- {w}" for w in res.get("warnings") or [])
            return msg
        return "OK 已发布，页面将自动刷新"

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
        # dead：走法归零是真故障（棋子卡死），保留 HEAD 既有回滚保护不变。
        if dead:
            rollback_last()
            session.reload(full=False)
            # 回滚只换回旧版本，当前对局原样保留（绝不重开）
            session.state = copy.deepcopy(state_before)
            session._write_state(session.state)
            session.state_rev += 1
            self.emit("error", "发布后自检失败，已自动回滚（当前对局保留）",
                      "、".join(dead) + " 在线上完全不能动")
            raise PublishError(
                "发布后自检发现规则没有真正生效：" + "、".join(dead)
                + " 在线上完全不能动，已自动回滚。请检查引擎里对应走法分支是否被正确修改"
                  "（不要只改 JSON 就以为生效）。")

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
