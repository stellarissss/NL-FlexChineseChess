"""复杂度量化器：纯函数、零依赖、微秒级确定性中文启发式。

设计整合自两项开源方案，并针对中文棋类领域特征定制：
  · taskgauge（jhammant/taskgauge）：确定性词法分层 + 可解释信号明细；
  · cost-aware-agent-router（imranmali/cost-aware-agent-router）：
    tier → BudgetPolicy 映射 + 运行时 escalation 单调升档。

全部为本地文本/结构统计：零 LLM 调用、零网络、零第三方依赖、无全局可变状态，
不占用任务时间。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List

TIERS = ("small", "medium", "large", "overhaul")
TIER_INDEX = {t: i for i, t in enumerate(TIERS)}

# 分数 → 档位阈值（下界，严格小于下一档）
SCORE_THRESHOLDS = (25, 50, 75)

# 各档预算策略：单调不降；small 与既有基线逐项一致，保证小改不退化。
_POLICY_TABLE: Dict[str, Dict[str, int]] = {
    "small":    {"hard_budget": 360, "max_steps": 300, "eval_quota": 240,
                 "max_worker_steps": 12, "max_workers": 4, "escalate_step_hint": 6},
    "medium":   {"hard_budget": 480, "max_steps": 400, "eval_quota": 320,
                 "max_worker_steps": 16, "max_workers": 4, "escalate_step_hint": 10},
    "large":    {"hard_budget": 660, "max_steps": 550, "eval_quota": 450,
                 "max_worker_steps": 20, "max_workers": 4, "escalate_step_hint": 16},
    "overhaul": {"hard_budget": 900, "max_steps": 750, "eval_quota": 600,
                 "max_worker_steps": 24, "max_workers": 4, "escalate_step_hint": 24},
}

# 运行时升档的写入量门槛（按 workload 下界）
_WORKLOAD_THRESHOLDS = (("small", 0), ("medium", 14), ("large", 32), ("overhaul", 56))

# 棋种名（用于换棋种/新建判定；不含单字「棋」，避免误匹配「棋局」等泛词）
GAME_NAMES = (
    "中国象棋", "国际象棋", "飞行棋", "五子棋", "军棋", "陆战棋", "跳棋", "围棋",
    "象棋", "斗兽棋", "黑白棋", "四子棋", "六子棋", "大富翁", "俄罗斯方块",
    "扫雷", "贪吃蛇", "连连看", "数独", "推箱子", "麻将", "扑克", "拼图",
)

# 换棋种 / 新建 / 整份重写动词
_CONVERT_VERBS = ("改成", "换成", "变成", "改造为", "改为", "换为", "转为", "重做为")
_CREATE_WORDS = ("新建", "做一个", "从零", "重做", "整份", "全部规则", "整体重写", "重头")
_GAME_NAME_RE = re.compile("|".join(re.escape(x) for x in sorted(GAME_NAMES, key=len, reverse=True)))
_CONNECTOR_RE = re.compile(r"并且|同时|还要|另外|以及|然后|而且|，|；|。|、")

# 分区关键词：命中即计一个分区（同分区不叠分）
_SECTION_KEYWORDS: Dict[str, tuple] = {
    "board":   ("board", "棋盘", "格子", "大小", "尺寸", "行列", "形状", "地形", "区域", "格"),
    "pieces":  ("pieces", "棋子", "兵种", "兵", "车", "马", "炮", "象", "士", "将", "帅", "卒", "王", "后"),
    "goal":    ("goal", "胜负", "胜利", "结束", "赢", "输", "和棋", "将死", "目标"),
    "turn":    ("turn", "回合", "先手", "行动", "轮到", "走", "步数", "次序"),
    "effects": ("effects", "吃子", "复活", "特效", "落子后", "吃后", "触发", "额外"),
    "ai":      ("ai", "评估", "难度", "搜索", "智能"),
    "defs":    ("defs", "规则", "原语", "表达式", "走法", "吃法", "命", "跳"),
}
_SECTION_KEYS = tuple(_SECTION_KEYWORDS.keys()) + ("setup", "meta")


@dataclass(frozen=True)
class BudgetPolicy:
    """单轮运行的预算策略；全部为确定性整数/秒值。"""

    hard_budget: float
    max_steps: int
    eval_quota: int
    max_worker_steps: int
    max_workers: int
    escalate_step_hint: int
    tier: str = "small"


@dataclass(frozen=True)
class ComplexityEstimate:
    """复杂度量化结果：档位 + 0-100 分 + 可解释信号明细 + 预算策略。"""

    tier: str
    score: int
    signals: List[Dict[str, Any]] = field(default_factory=list)
    budget: BudgetPolicy = field(default_factory=lambda: policy_for_tier("small"))


def policy_for_tier(tier: str) -> BudgetPolicy:
    """取指定档位的 BudgetPolicy（纯查表）。"""
    t = tier if tier in _POLICY_TABLE else "small"
    return BudgetPolicy(tier=t, **_POLICY_TABLE[t])


# 进展感知护栏的硬闸阈值：默认 200（不降），复杂任务按档放宽，但真卡死照拦。
DUP_LIMIT_BY_TIER = {"small": 200, "medium": 240, "large": 320, "overhaul": 400}


def dup_limit_for_tier(tier: str) -> int:
    """档位 → LoopGuard 硬闸阈值（单调不降，small 保持 200）。"""
    return DUP_LIMIT_BY_TIER.get(tier, 200)


def tier_for_score(score: int) -> str:
    """分数 → 档位（<25 small / <50 medium / <75 large / ≥75 overhaul）。"""
    s = max(0, min(100, int(score)))
    for t, bound in zip(TIERS[:3], SCORE_THRESHOLDS):
        if s < bound:
            return t
    return "overhaul"


def _signal(name: str, weight: int, detail: str) -> Dict[str, Any]:
    return {"name": name, "weight": int(weight), "detail": detail}


def estimate_complexity(command: str, game_meta: dict,
                        current_game: dict) -> ComplexityEstimate:
    """量化一条自然语言改造指令的复杂度（纯函数、微秒级、可单测）。

    - command：玩家指令原文；
    - game_meta：session.meta()（保留入参供扩展，当前判定不依赖其内容以保持确定性）；
    - current_game：当前 game.json 字典（提供 defs / pieces / 分区结构信号）。
    """
    text = str(command or "")
    signals: List[Dict[str, Any]] = []
    raw = 0

    # ① 换棋种 / 新建 / 整份重写：主权重信号
    names = list(dict.fromkeys(_GAME_NAME_RE.findall(text)))
    has_verb = any(v in text for v in _CONVERT_VERBS)
    is_convert = has_verb and bool(names)
    is_create = any(w in text for w in _CREATE_WORDS)
    major = is_convert or is_create
    if is_convert:
        w = 58
        raw += w
        signals.append(_signal("game_conversion", w,
                               "→".join(names) if len(names) >= 2 else f"目标 {names[0]}"))
    elif is_create:
        w = 48
        raw += w
        hit = next((x for x in _CREATE_WORDS if x in text), "")
        signals.append(_signal("new_or_full_rewrite", w, f"命中「{hit}」"))

    # ② 分区关键词：先把棋种名扣掉，避免「象棋」里的「象」污染 pieces 统计
    clean = text
    for nm in names:
        clean = clean.replace(nm, " ")
    hit_sections = [s for s, kws in _SECTION_KEYWORDS.items()
                    if any(k in clean for k in kws)]
    if hit_sections:
        w = 5 * len(hit_sections)
        raw += w
        signals.append(_signal("sections", w, ",".join(hit_sections)))

    # ③ 多条件连接词 / 分句数
    clauses = len(_CONNECTOR_RE.findall(text))
    if clauses:
        w = min(12, 2 * clauses)
        raw += w
        signals.append(_signal("connectives", w, f"{clauses} 处分句/连接词"))

    # ④ 指令长度分档
    n = len(text)
    if n >= 200:
        w = 14
    elif n >= 100:
        w = 10
    elif n >= 50:
        w = 6
    elif n >= 20:
        w = 3
    else:
        w = 0
    if w:
        raw += w
        signals.append(_signal("command_length", w, f"{n} 字符"))

    # ⑤ 结构信号：只在整体改造语境下放大，避免复杂底子把小改误升档
    cg = current_game if isinstance(current_game, dict) else {}
    defs_n = len(cg.get("defs") or {}) if isinstance(cg.get("defs"), dict) else 0
    pieces_n = len(cg.get("pieces") or {}) if isinstance(cg.get("pieces"), dict) else 0
    sec_n = sum(1 for k in _SECTION_KEYS if cg.get(k))
    if major:
        w = min(8, defs_n // 8 + pieces_n // 6 + max(0, sec_n - 6))
        if w:
            raw += w
            signals.append(_signal("structure", w,
                                   f"defs={defs_n}, pieces={pieces_n}, sections={sec_n}"))
    else:
        signals.append(_signal("structure", 0, "局部改造：结构信号不计入"))

    score = max(0, min(100, int(raw)))
    tier = tier_for_score(score)
    return ComplexityEstimate(tier=tier, score=score, signals=signals,
                              budget=policy_for_tier(tier))


def _workload(writes_summary: Dict[str, Any]) -> int:
    """把实测写入量折算成单一标量工作量。"""
    s = writes_summary if isinstance(writes_summary, dict) else {}
    changed = s.get("changed_files") or 0
    touched = s.get("touched_sections")
    if not isinstance(touched, int):
        touched = len(touched) if hasattr(touched, "__len__") else 0
    defs_delta = s.get("defs_delta") or 0
    spawn_count = s.get("spawn_count") or 0
    try:
        return (int(changed) * 4 + int(touched) * 6
                + int(defs_delta) * 2 + int(spawn_count) * 5)
    except (TypeError, ValueError):
        return 0


def escalate(estimate: ComplexityEstimate,
             writes_summary: Dict[str, Any]) -> BudgetPolicy:
    """按实际写入量单调升档（只升不降），返回提额后的 BudgetPolicy。

    - 输入 estimate（ComplexityEstimate）与 writes_summary；
    - 实测工作量超过当前档位时才提升，绝不回退到更低档；
    - 纯函数：不修改入参、无全局状态。
    """
    cur = estimate.budget if isinstance(getattr(estimate, "budget", None), BudgetPolicy) \
        else policy_for_tier(getattr(estimate, "tier", "small"))
    workload = _workload(writes_summary)
    target = cur.tier
    for t, threshold in _WORKLOAD_THRESHOLDS:
        if workload >= threshold:
            target = t
    if TIER_INDEX[target] < TIER_INDEX[cur.tier]:
        target = cur.tier
    return policy_for_tier(target)
