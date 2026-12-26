#!/usr/bin/env python3
"""构建自检：引擎级随机对局 + 状态不变量 + 能力契约校验。

用法： python tools/selftest.py <build_root> [game_id] [plies]
输出： 单行 JSON {ok, errors, warnings, stats}

判定分级（关键：不因为「随机 / 异步 / 实时」驳回构建）

  硬错误（打回）
    · legal_actions 返回的动作，在同一时刻 apply_action 拒绝 —— 查询与执行
      对「合法」有分歧，玩家点到提示点必然报「非法移动」。这是唯一的硬契约。
    · 随机对局中连续非法动作、结构/坐标错误、轮到无人能走且 ai_action 不代走。
    · 落子类棋子（place: true）又写了非空 moves：同一枚棋子同时产出 place 与
      move 两种动作（提示点翻倍、move 不触发 on_place 效果）—— 见 place_moves_errors。
    · 开局/首手就分出胜负（随机对局 applied<=1 且 state=ended 且有 winner）：
      goal.when 过易或恒真（典型：合法点谓词恒空 + 子数比较、判终局 def 写反）——
      ENG-P0-026（QA-LIVE-007 C2/C2b 黑白棋首手即终局却过校验）。
  警告（放行）
    · 同一局面两次查询结果不同（活随机）：允许，但要求前端重同步 + apply 只按
      静态规则校验；建议 manifest 声明 capabilities.randomness="live"。
    · 声明了实时却整局 tick 都没推进过状态；开局签名在多种子下抖动。
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import sys
import tempfile
import time
import traceback
from pathlib import Path

MAX_PLIES_DEFAULT = 60
OPENING_SAMPLES = 3          # 开局签名取多个随机种子，避免随机设计下单次抖动误报
PROBE_PER_SIDE = 8           # 每方抽多少个动作做「可执行性探针」


def _norm(acts) -> list:
    """动作归一化，用于集合比较。"""
    out = []
    for a in acts or []:
        if not isinstance(a, dict):
            out.append(("?", repr(a), ()))
            continue
        out.append((a.get("type"), a.get("piece_id"), tuple(a.get("to") or ())))
    return sorted(out)


def _sample(seq: list, n: int) -> list:
    """均匀抽样（保持顺序稳定），用于控制大棋盘上的探针成本。"""
    seq = list(seq)
    if len(seq) <= n:
        return seq
    step = len(seq) / float(n)
    return [seq[int(i * step)] for i in range(n)]


def _caps(manifest: dict) -> dict:
    c = manifest.get("capabilities")
    if not isinstance(c, dict):
        c = {}
    rt = c.get("realtime")
    hz = 1.0
    if isinstance(rt, dict):
        try:
            hz = float(rt.get("tick_hz") or 1)
        except Exception:
            hz = 1.0
    elif isinstance(rt, (int, float)):
        hz = float(rt)
    return {
        "randomness": str(c.get("randomness") or "state").lower(),
        "realtime": bool(rt),
        "tick_hz": max(0.2, min(hz, 10.0)),
        "async_actions": bool(c.get("async_actions")),
        "declared": bool(c),
    }


def _actable(eng, state) -> list:
    """引擎声明的可行动方；未实现则退化为严格轮流。"""
    fn = getattr(eng, "actable_sides", None)
    sides = []
    if fn:
        try:
            sides = [s for s in (fn(state) or []) if isinstance(s, str) and s]
        except Exception:
            sides = []
    if not sides:
        cur = state.get("current_turn")
        sides = [cur] if cur else []
    return sides


def opening_terminal_errors(eng, state) -> list:
    """「开局即终局」硬校验：new_state() 不得已经结束 / 已经满足胜负条件。

    2026-12 线上事故（QA-LIVE-002 C2 黑白棋）：goal.when 里的「终局判据」
    （othello.over）因谓词写反在开局就恒真，走一手就判红胜；而校验只看
    「能不能走」，一路放行。这里在开局局面直接评一次 goal：只要 new_state()
    返回时 game_status 已是 ended，或任一胜负/和棋条件已经成立，就硬拦。
    """
    errs = []
    if not isinstance(state, dict):
        return errs
    gs = state.get("game_status") or {}
    if isinstance(gs, dict) and gs.get("state") == "ended":
        errs.append(
            "开局即终局：new_state() 直接返回 state=ended"
            f"（winner={gs.get('winner')!r}, win_condition={gs.get('win_condition')!r}）："
            "开局必须是 playing。请检查 new_state 里的初始摆子/回合开始效果是否把胜负判掉了。")
        return errs
    fn = getattr(eng, "evaluate_goals", None)
    if not callable(fn):
        return errs
    try:
        sides = list(getattr(eng, "sides", None) or [state.get("current_turn") or "red"])
    except Exception:
        sides = [state.get("current_turn") or "red"]
    deadline = time.time() + 2.0
    for actor in sides:
        if time.time() > deadline:
            break
        try:
            out = fn(state, actor=actor)
        except Exception:
            continue
        if out:
            errs.append(
                "开局即终局：new_state() 不做任何动作就已经满足终局条件"
                f"（section={out.get('section')!r}, winner={out.get('winner')!r}, "
                f"win_condition={out.get('win_condition')!r}, 求解侧={actor!r}）。"
                "常见原因：goal.win/lose/draw 的 when 在空局面/初始摆子上恒真，"
                "或「判终局」的 defs 写反了（例如无合法动作/已结束这类谓词开局就返回 true）。"
                "请修正 goal.when 或 setup 摆子，让开局是 playing。")
            break
    return errs


def opening_no_action_errors(eng, state) -> list:
    """「开局没有任何合法动作」硬校验（ENG-P0-022）。

    2026-12 线上事故（QA-LIVE-005 C2 黑白棋草稿）：rev.flips 写
    `ray(pos, dir, -1, false)`（pass=false 遇子即停 → 恒空）→ 开局 0 个合法落点；
    而 goal.draw 在空局面就成立，selftest 先报了「开局即终局」，Agent 便一直去改
    goal，没往落点表达式上看。旧随机对局循环里虽然也会报「对局卡死」，但那要等
    开局签名/探针/稳定性都跑完，且错误跟着「对局卡死」措辞走，指不到 ray/take_while。

    判定口径（宁松不误报）：
      · 只统计「引擎声明的可行动方」的 legal_actions —— **单方无动作不报**（另一方
        还能走，且 turn.skip 会在换手时自动跳过这一方，属正常设计）；
      · 任何一方有动作 → 不报；
      · 任何一方 ai_action 能给出动作 → 不报（AI 代走类设计）；
      · 只有「所有可行动方都没有任何合法动作、AI 也不代走」才硬拦。
    注：turn.skip 只在 apply_action 结算换手时求值，开局就没有动作时走不到换手，
    skip 救不了（文案里会点明）。
    """
    errs = []
    if not isinstance(state, dict):
        return errs
    sides = _actable(eng, state)
    if not sides:
        return errs
    # 「所有方都没动作」按全部阵营算（不只当前可行动方）：只要还有任何一方能走，
    # 就不算「开局没有任何合法动作」（单方无动作是 turn.skip / 判负兜底的事，不在此报）。
    all_sides = [x for x in (getattr(eng, "sides", None) or []) if isinstance(x, str) and x]
    check_sides = sides if any(x not in all_sides for x in sides) else (all_sides or sides)
    total = 0
    detail = []
    for s in check_sides:
        try:
            acts = [a for a in (eng.legal_actions(state, side=s) or [])
                    if isinstance(a, dict)]
        except Exception:
            acts = []
        total += len(acts)
        n_cand = None
        if hasattr(eng, "candidate_actions"):
            try:
                cand = eng.candidate_actions(state, side=s)
                n_cand = len(cand) if isinstance(cand, (list, tuple)) else None
            except Exception:
                n_cand = None
        detail.append(f"{s}: legal={len(acts)}"
                      + (f", candidate={n_cand}" if n_cand is not None else ""))
    if total > 0:
        return errs
    # AI 代走：开局无动作但对局能由 ai_action 启动 → 不算卡死
    for s in sides:
        try:
            if hasattr(eng, "ai_action") and eng.ai_action(state, s):
                return errs
        except Exception:
            continue
    extra = []
    try:
        rules = getattr(eng, "rules", None)
        turn = getattr(rules, "turn", None) or {}
        if turn.get("skip") is not None:
            extra.append("游戏声明了 turn.skip，但 turn.skip 只在换手（apply_action 结算）时求值，"
                         "开局所有方都没有动作就走不到换手 —— 先把可下的动作修出来。")
    except Exception:
        pass
    inter = str(getattr(eng, "interaction", "") or "")
    if inter == "place":
        extra.append("落点类（place）排查顺序：① place_targets（棋子级优先，其次顶层）是否恒返回空 —— "
                     "先单独求值看长度（{\"len\": …}）；② 落点 def 里的 ray(origin, dir, len, pass)："
                     "pass 默认 false = 遇子即停，要贯通整条线（黑白棋夹子/五子棋连子线）必须传 true；"
                     "③ take_while/drop_while/filter 的谓词方向是否写反（遇到第一项就 false → 列表恒空）；"
                     "④ 手写嵌套 map 造坐标网格时内层 it/idx 遮蔽外层。")
    elif inter:
        extra.append("走子类（move）排查顺序：pieces.<type>.moves 是否为空 / 表达式恒返回空列表；"
                     "moves 里引用的 def 是否恒空；turn.legal 是否把动作全过滤掉。")
    msg = ("开局没有任何合法动作（对局卡死）：可行动方 " + "；".join(detail)
           + "。所有可行动方在开局都没有任何合法动作，对局从起点就没法开始。")
    if extra:
        msg += "\n" + "".join(extra)
    hint = stuck_hints(eng, state, sides)
    if hint:
        msg += "\n" + hint
    # ENG-P0-032（V4.1.1）：末尾补通用恢复建议（不含棋种名），避免 Agent 在硬错后
    # 用连续 patch_rules 试错把时间预算烧光（QA-LIVE-009 C2）。
    msg += ("\n修改建议：按上面排查顺序修；若同一错误反复出现，优先用 write_file "
            "整体重写 game.json（而非连续 patch_rules 试错）。")
    errs.append(msg)
    return errs


def goal_lang_errors(eng, state) -> list:
    """goal.when 里的语义错误显式暴露（ENG-P0-022）。

    种子（QA-LIVE-005 C1 五子棋草稿）：five.at 用 >= 去比较列表、line.len 用 + 把两个
    take_while 返回的列表拼在一起 → evaluate_goals 里 `except LangError: hit = False`
    把语义错误吞掉：连五永远判不赢，也永远没有任何报错，selftest 一路全绿。

    这里用与引擎完全相同的口径（_make_runtime + _root + g['when']）把各 section 的
    条件直接求值一次，LangError 原样硬报出来（不影响正常求值结果）。
    """
    out = []
    try:
        from core.lang.runtime import LangError
    except Exception:
        return out
    goal = getattr(getattr(eng, "rules", None), "goal", None)
    if not isinstance(goal, dict):
        return out
    try:
        rt = eng._make_runtime(state)
    except Exception:
        return out
    actor = state.get("current_turn") if isinstance(state, dict) else None
    for section in ("win", "lose", "draw"):
        for g in (goal.get(section) or []):
            try:
                side = actor
                if hasattr(eng, "_goal_side"):
                    side = eng._goal_side(g.get("for"), actor)
                env = eng._root(rt, state, side=side, actor=actor)
                g["when"](env)
            except LangError as e:
                out.append(
                    f"goal.{section}（id={g.get('id')!r}）求值抛出语义错误：{e}。"
                    "引擎 evaluate_goals 会把 LangError 当作条件不成立吞掉 → 该胜负/和棋条件"
                    "永远不成立（对局静默错判 / 该赢的不赢）。检查该条件用到的 defs："
                    "take_while / filter / map / ray / slice 返回的是列表，参与 + - 或 >= "
                    "比较前要先 {\"len\": …} 计数。")
                if len(out) >= 2:
                    return out
            except Exception:
                continue
    return out


_ACTION_EVENTS = ("on_move", "on_place", "on_capture")
_EVENT_ALIASES = {
    "move": "on_move", "moved": "on_move", "placed": "on_place", "place": "on_place",
    "capture": "on_capture", "captured": "on_capture",
    "turn_start": "on_turn_start", "turn_end": "on_turn_end",
    "skip": "on_turn_skip", "turn_skip": "on_turn_skip",
    "start": "on_turn_start", "end": "on_turn_end",
}


def _effect_event_name(raw) -> str:
    """归一化 effects[].on（与 core/lang/compile.py 的 EVENT_ALIASES 口径一致）。"""
    if not isinstance(raw, str):
        return ""
    ev = raw.strip()
    ev = _EVENT_ALIASES.get(ev, ev)
    if ev.startswith("effect."):
        ev = ev[len("effect."):]
    return _EVENT_ALIASES.get(ev, ev)


def _is_action_dest_var(node) -> bool:
    """node 是否 {"var": "action.to"} / {"var": "dest"}（含带下标路径 action.to.0 等）。"""
    if not isinstance(node, dict) or len(node) != 1 or "var" not in node:
        return False
    v = node.get("var")
    if not isinstance(v, str):
        return False
    v = v.strip()
    return (v in ("action.to", "dest")
            or v.startswith("action.to.") or v.startswith("dest."))


def _is_piece_at_dest(node) -> bool:
    """node 是否 {"piece_at": {"var": "action.to"|"dest"}}。"""
    if not isinstance(node, dict) or len(node) != 1 or "piece_at" not in node:
        return False
    return _is_action_dest_var(node.get("piece_at"))


def _iter_selfkill_calls(node):
    """递归找出 {"kill": <piece_at(action.to|dest)>} 节点（包在 if/let/for_each 里也算）。

    只认 kill 的直接参数是 piece_at(action.to|dest)：kill(captured)、
    kill(piece_at(action.from))、kill(self) 等正常/刻意玩法不会被匹配。
    """
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "kill" and _is_piece_at_dest(v):
                yield node
            yield from _iter_selfkill_calls(v)
    elif isinstance(node, list):
        for x in node:
            yield from _iter_selfkill_calls(x)


def effects_selfkill_errors(game) -> list:
    """硬错误：动作类事件的 effects 里 kill(piece_at(action.to|dest)) 会杀掉刚走完的自己。

    seed（QA-LIVE-010 C3/C3b 斗兽棋入穴判胜不成立）：交付的 game.json 写了
      {"on":"on_move","when":{"!=":[{"piece_at":{"var":"action.to"}},null]},
       "do":[{"kill":{"piece_at":{"var":"action.to"}}}]}
    但 core/lang/engine.py::_do_move 在动作执行时已把目标格敌子置 is_alive=False 并
    view.rebuild()；随后 _after_move_effects 跑 on_move 时，piece_at(action.to) 返回的
    就是刚落位的**己方**棋子 → 每走一步自杀一子（进兽穴的那枚也当场死）→ 依赖该子存活
    的判胜条件永不成立；「吃光/困毙」判定也被污染（吃子本来就不是 effects 在做）。

    判定口径（宁松不误报）：
      · 只看 on_move / on_place / on_capture 三种动作类事件（回合类事件没有 action 绑定）；
      · 只认 do/when 里（任意嵌套 if/let/... 内）出现 {"kill": {"piece_at": X}} 且
        X 是 {"var": "action.to"} / {"var": "dest"}（或带下标路径）的直接形态；
      · kill(captured) / kill(piece_at(action.from)) / kill(self) 一律不报。
    """
    out = []
    if not isinstance(game, dict):
        return out
    effs = game.get("effects")
    if not isinstance(effs, list):
        return out
    for i, raw in enumerate(effs):
        if not isinstance(raw, dict):
            continue
        ev = _effect_event_name(raw.get("on"))
        if ev not in _ACTION_EVENTS:
            continue
        hits = list(_iter_selfkill_calls(raw.get("do"))) + \
            list(_iter_selfkill_calls(raw.get("when")))
        if not hits:
            continue
        var_used = "dest"
        try:
            node = hits[0]
            v = node["kill"]["piece_at"].get("var")
            if isinstance(v, str) and v.strip():
                var_used = v.strip()
        except Exception:
            pass
        out.append(
            f"effects[{i}]（on={ev}）里有 kill(piece_at({var_used}))：动作类事件在动作"
            "「执行之后」才触发 —— 引擎已先把目标格上的敌子自动吃掉（_do_move 置 "
            "is_alive=false 并重建视图；被吃子绑定在 captured / action.captured，"
            "没吃到子时为 null）。此刻 action.to（与 dest 同义）上就是刚落位的「己方」"
            "棋子，所以 kill(piece_at(action.to)) 杀掉的是走子自己：实测每走一步少一子"
            "（持续自毁），依赖这枚棋子存活/位置的判胜条件（例如「某子到达指定区域」"
            "「某子仍在场」）永远不成立；「吃光/困毙」类判定同样被污染（吃子本来就不是 "
            "effects 在做）。另注意：动作类事件里 piece_at(action.to) 移动后必不为 null"
            "（就是走子自己），拿它当「目标格有人」的条件也恒真。"
            "修法：① 直接删掉这条 kill —— 走子吃子由引擎自带（_do_move 已处理），"
            "不需要写 effects；② 要引用被吃子请用 captured / action.captured"
            "（没吃到子为 null）；③ 若确实想做「走一步自毁」的玩法，请用 "
            "{\"kill\": {\"var\": \"self\"}} 并配明确的 when 条件，"
            "不要用 kill(piece_at(action.to))。"
        )
    return out


def place_moves_errors(eng) -> list:
    """硬错误：同一枚（类）棋子既声明 place 又写了非空 moves（ENG-P0-024）。

    2026-12 线上事故（QA-LIVE-006 C2/C2b 黑白棋）：pieces.stone 写了 "place": true，
    又把黑白棋的**落点表** rev.legal_targets 塞进 "moves":[{"rev.legal_targets": …}]
    （顶层 place_targets 也是同一个 def）→ 每方 legal_actions 12 个动作
    （4 个 place + 8 个 move）、HTTP valid_moves=12、前端提示点 12 个、AI 的动作池
    也含这 8 条 move。move 动作走「移动」通道、绕过 on_place：棋子被「挪」到可翻子
    格却不翻子（黑白棋规则被绕过）。而静态门禁一路全绿：place_target_warnings 只在
    「place 且没写 place_targets」时才提 moves，C2 写了顶层 place_targets 就完全静默。

    判定口径（宁松不误伤）：
      · 只报「place 为真 且 moves 为非空列表（有动作定义）」的棋子；
      · moves 缺省或写成 []（空数组）= 该棋子不会产出 move 动作 → 不报（五子棋类）；
      · 纯走子类（place 缺省/false；象棋/斗兽棋）→ 不报。
    与 place_target_warnings 去重：place+moves 的棋子不再走「还写了 moves」那条软警告
    （硬错误已经把字段、后果、修法说全了）。
    """
    out = []
    rules = getattr(eng, "rules", None)
    if rules is None:
        return out
    pieces = getattr(rules, "pieces", None) or {}
    for ptype, pdef in pieces.items():
        if not getattr(pdef, "place", False):
            continue
        moves = getattr(pdef, "moves", None)
        n = len(moves) if isinstance(moves, (list, tuple)) else 0
        if n <= 0:
            continue
        out.append(
            f"落子类棋子 {ptype!r} 同时声明了 place 与 moves：pieces.{ptype}.place=true "
            f"且 pieces.{ptype}.moves 非空（{n} 条走法定义）。同一枚棋子会同时产出 "
            "type=place 与 type=move 两种动作 → 每个合法点多出一条 move 动作，合法动作数"
            "与前端提示点翻倍；这些 move 动作走「移动」通道、不触发 on_place 类效果"
            "（不翻子 / 不计落点效果），AI 的动作池同样混进它们 → 玩家、提示点、AI 与前端"
            "都会分叉（实测：某落子类棋种 4 个合法点、2 枚棋子 → 12 个动作而不是 4 个）。"
            f"修法：落子类棋子的 moves 请清空为 [] 或直接删掉该字段，合法落点只写在 "
            f"place_targets（棋子级 pieces.{ptype}.place_targets，或顶层 place_targets，"
            "形如 {\"<你的合法落点 def>\": {}}）；如确需同一棋子既能落子又能走子，"
            "请拆成两个 piece type 分别定义（一个 place:true 且 moves 为空，一个 "
            "place:false 带 moves），或用 turn.legal / effects 显式区分两种动作。")
    return out


def stuck_hints(eng, state, sides) -> str:
    """「对局卡死」的可行动作诊断建议（只读、纯静态，不改变判定）。

    2026-12 线上事故（QA-LIVE-002 N1）：五子棋草稿实际是把 interaction 留在
    move（空 setup 又没棋子）导致 0 合法动作，但报错只说「该方棋子全部动不了 /
    ai_action 也不代走」，Agent 读不懂该查哪里，反复翻 validate/engine 直到
    撞上步数上限。这里按「候选动作是否有 / 交互方式 / 兵种 place 配置」给出
    可直接执行的检查清单。
    """
    hints = []
    try:
        inter = str(getattr(eng, "interaction", "") or "")
        rules = getattr(eng, "rules", None)
        pieces = getattr(rules, "pieces", None) or {}
        try:
            place_types = [t for t, p in pieces.items() if getattr(p, "place", False)]
        except Exception:
            place_types = []
        alive = [p for p in (state.get("pieces") or [])
                 if isinstance(p, dict) and p.get("is_alive", True)]
        if not alive and inter != "place":
            hints.append(
                f"开局没有任何棋子且 interaction={inter!r}（不是 place）："
                '落子类棋种必须在 game.json 顶层写 interaction: "place"，并给落子兵种写 '
                "place: true（place_targets 省略=全盘空格）。")
        elif inter == "place" and not place_types:
            hints.append(
                "interaction=place 但没有任何兵种声明 place: true → 落子动作集为空；"
                "请在 pieces.<type> 里加 place: true（可用 place_targets 限定落点）。")
        # 行动点预算为 0：legal_actions 会在 steps_remaining<=0 时直接返回空
        ts = state.get("turn_steps") if isinstance(state.get("turn_steps"), dict) else {}
        try:
            allowed = int(ts.get("allowed", 1) or 0)
        except (TypeError, ValueError):
            allowed = 1
        if sides and ts.get("side") == sides[0] and allowed <= 0:
            hints.append(
                "本回合行动点 allowed=0（legal_actions 在剩余步数 <=0 时直接返回空）："
                "检查 turn.action_points 是否被写成 0 / 随机表达式掷出 0。")
            cand = None
        else:
            cand = None
            if hasattr(eng, "candidate_actions"):
                try:
                    cand = eng.candidate_actions(state, side=(sides[0] if sides else None))
                except Exception:
                    cand = None
        if isinstance(cand, list):
            if len(cand) == 0:
                hints.append(
                    "candidate_actions 也是 0：检查 setup 是否漏摆棋子（空盘 + 走子玩法必卡）、"
                    "pieces.<type>.moves 是否为空、place_targets 是否恒返回空"
                    "（引用了不存在的 def / 空区域）或棋子被区域/阻挡规则全部钉死。")
            else:
                hints.append(
                    f"candidate_actions 有 {len(cand)} 个动作却被 legal_actions 过滤为 0："
                    "检查 turn.legal 表达式（动作合法性最后一道过滤器）是否写反或恒假。")
    except Exception:
        pass
    return ("可行动作诊断建议：" + "；".join(hints)) if hints else ""


def place_target_warnings(eng) -> list:
    """软警告：落子类棋子（place）没声明 place_targets → 落点不受约束（全盘空格）。

    种子（QA-LIVE-003 C2 黑白棋草稿）：`pieces.stone` 写了 "place": true，又照移动类
    棋子的习惯写了 "moves": [{move.place_empty}] —— 但 place 的合法落点只认
    place_targets（棋子级优先，其次顶层 place_targets），moves 只影响「移动」类走法。
    结果 legal_actions 返回全盘 60 个空格（本该只有 4 个能夹子的落点），
    且同一枚棋子同时产出 move 与 place 两种动作。

    只警告不拦发布：像五子棋那样「放哪都行」的玩法本来就合法（只是显式写
    place_targets 更清楚）。

    去重（ENG-P0-024）：place 且 moves 非空的棋子已由 place_moves_errors 硬拦
    （并把字段/后果/修法说全），这里不再重复那条软提示，也不对它们报「全盘都是
    落点」的告警——硬错误已经把该棋子挡在发布之外了。
    """
    out = []
    rules = getattr(eng, "rules", None)
    if rules is None:
        return out
    pieces = getattr(rules, "pieces", None) or {}
    top = getattr(rules, "place_targets", None)
    for ptype, pdef in pieces.items():
        if not getattr(pdef, "place", False):
            continue
        if getattr(pdef, "place_targets", None) is not None or top is not None:
            continue
        moves = getattr(pdef, "moves", None)
        if (len(moves) if isinstance(moves, (list, tuple)) else 0) > 0:
            continue      # 已由 place_moves_errors 硬拦（去重）
        out.append(
            f"落子类棋子 {ptype!r} 声明了 place 但没写 place_targets："
            "当前所有空格都是合法落点（若这就是「放哪都行」的玩法可忽略本告警；"
            "想约束落点请写 place_targets，棋子级或顶层 place_targets 均可）。")
    return out


def _place_collinear_line(cells) -> str:
    """落点格全在一条直线上时返回线型说明，否则返回空串。"""
    if not cells:
        return ""
    if len({c[0] for c in cells}) == 1:
        return "x 相同（竖线）"
    if len({c[1] for c in cells}) == 1:
        return "y 相同（横线）"
    if len({c[0] - c[1] for c in cells}) == 1:
        return "x-y 相同（主对角线）"
    if len({c[0] + c[1] for c in cells}) == 1:
        return "x+y 相同（副对角线）"
    return ""


def opening_place_collinear_warnings(eng, state) -> list:
    """软警告：落子类（interaction=place）开局合法落点全部共线。

    种子（QA-LIVE-004 C1/C1b/C2/C2b）：Agent 手写嵌套 map 造坐标网格时内层 it/idx
    遮蔽外层（{"list":[it, idx]} 退化成 [t,t]）→ 落点从 W*H 坍成 min(W,H) 个对角线点
    （225→15、4→1），但 selftest 只看「有合法动作」照样全绿。

    只对 place 交互的落点集合告警：走子类（车/炮沿直线走）或落子类里某枚棋子的
    moves 全是直线，那是正常棋规，不在此列。只警告不拦发布。
    """
    out = []
    if getattr(eng, "interaction", None) != "place":
        return out
    try:
        w = int(getattr(eng, "width", 0) or 0)
        h = int(getattr(eng, "height", 0) or 0)
    except (TypeError, ValueError):
        return out
    if w <= 1 or h <= 1:
        return out
    for side in _actable(eng, state):
        try:
            acts = eng.legal_actions(state, side=side) or []
        except Exception:
            continue
        cells = []
        for a in acts:
            if not isinstance(a, dict) or a.get("type") != "place":
                continue
            to = a.get("to")
            if isinstance(to, (list, tuple)) and len(to) >= 2:
                try:
                    cells.append((int(to[0]), int(to[1])))
                except (TypeError, ValueError):
                    pass
        uniq = sorted(set(cells))
        if len(uniq) < 3:
            continue
        line = _place_collinear_line(uniq)
        if not line:
            continue
        sample = " ".join(f"({x},{y})" for x, y in uniq[:3])
        out.append(
            f"开局合法落点全部共线（{len(uniq)} 点，{side} 方，{line}；如 {sample}…）："
            "常见于手写嵌套 map 坐标网格时内层 it/idx 遮蔽外层（坐标退化成 [t,t]）"
            "或落点表达式写错；请检查 place_targets / moves 的坐标构造"
            "（全盘格用 {\"region\": \"board\"}）。")
    return out


def _where(state, action) -> str:
    pid = action.get("piece_id")
    to = list(action.get("to") or [])
    ptype = next((p.get("type") for p in state.get("pieces", [])
                  if p.get("id") == pid), "?")
    return f"{pid}({ptype}) → ({to[0] if to else '?'},{to[1] if len(to) > 1 else '?'})"


def _probe(eng, state, sides, caps) -> list:
    """可执行性探针：同一时刻查到的动作，必须能被 apply 接受。"""
    errs = []
    for side in sides:
        try:
            acts = eng.legal_actions(state, side=side)
        except Exception as e:
            errs.append(f"legal_actions(side={side}) 崩溃: {e}")
            continue
        if not isinstance(acts, list):
            errs.append(f"legal_actions(side={side}) 未返回 list（{type(acts).__name__}）")
            continue
        for a in _sample(acts, PROBE_PER_SIDE):
            if not isinstance(a, dict):
                errs.append(f"legal_actions 返回了非 dict 元素: {a!r}")
                break
            cp = copy.deepcopy(state)
            act = dict(a)
            act.setdefault("side", side)
            try:
                eng.apply_action(cp, act)
            except Exception as e:
                still = False
                try:
                    still = any(x.get("piece_id") == a.get("piece_id")
                                and list(x.get("to") or []) == list(a.get("to") or [])
                                for x in eng.legal_actions(state, side=side))
                except Exception:
                    pass
                if still:
                    errs.append(
                        f"{_where(state, a)} 在 legal_actions 里、apply_action 却拒绝（{e}）。"
                        "查询与执行对「合法」的判定不一致——这是唯一的硬契约。"
                        "常见原因：apply 忽略了动作里的 to 自己重选、apply 先改 state 再校验、"
                        "或 apply 重新掷骰（随机只能「选择」，不能「过滤」）。")
                else:
                    errs.append(
                        f"{_where(state, a)} 已从 legal_actions 消失，apply 也拒绝（{e}）："
                        "查询结果按当前规则就不该出现（活随机会这样，需保证 apply 只做静态校验）。")
                if len(errs) >= 4:
                    return errs
    return errs


def _probe_turn_mechanism(eng, state, configs) -> list:
    """行为探针：声明「每回合连走 N 步」就必须真的连走 N 步。

    静态校验（语法/配置/开局签名/可执行性）看不出「机制条目字段名写错
    → _find_active_mechanism 判未激活 → 回合照常切换」这类静默失效。
    2026-11-07 /chess1 实案：AI 写了 moves_per_turn=2 和 move_limits，
    validate 全绿，玩家走一步立刻换边。这里实走一步验证才算数。
    """
    errs = []
    rules = configs.get("rules") or {}
    try:
        n = int(rules.get("moves_per_turn") or 1)
    except (TypeError, ValueError):
        n = 1
    limits = ((state.get("mechanisms") or {}).get("move_limits")) or []
    if not isinstance(limits, list) or not limits:
        return errs
    for it in limits:
        if not isinstance(it, dict):
            continue
        try:
            lim = max(n, int(it.get("limit") or 1))
        except (TypeError, ValueError):
            lim = n
        if lim < 2:
            continue
        side = it.get("side")
        if side not in ("red", "black"):
            continue
        st = copy.deepcopy(state)
        st["current_turn"] = side
        try:
            acts = [a for a in eng.legal_actions(st, side=side)
                    if isinstance(a, dict) and a.get("type") == "move"]
        except Exception:
            continue
        if not acts:
            continue
        applied = False
        for cand in acts[:3]:
            a = dict(cand)
            a["side"] = side
            trial = copy.deepcopy(st)
            try:
                trial = eng.apply_action(trial, a)
            except Exception:
                continue
            st = trial
            applied = True
            break
        if not applied:
            continue
        if (st.get("game_status") or {}).get("state") == "ended":
            continue  # 恰好吃将结束，不判失败
        if st.get("current_turn") != side:
            errs.append(
                f"声明「{side} 每回合连走 {lim} 步」，但实走第 1 步就换边到 "
                f"{st.get('current_turn')}：机制条目未激活。检查 item 是否带 "
                f"remaining 字段（_find_active_mechanism 按它判激活），"
                f"以及 apply_post_move_mechanisms 是否真的把 switch_turn 置 False。")
            break
    return errs

def _probe_turn_rhythm(eng, state, configs) -> list:
    '''回合节奏探针：行动点门禁 / 换手结算 / 0 步架空（2026-11-08 /chess1 实案）。

    静态校验看不出「行动点预算只影响换手、不参与落子门禁」，也看不出
    「current_turn 与预算不同步 → 玩家被架空 / 对局突然结束」。这里用固定
    掷骰序列实走一局，逐条验证回合节奏不变量；任何一条不满足就打回构建。
    '''
    errs = []
    rs = (configs.get("rules") or {}).get("random_steps") or {}
    if not rs.get("enabled"):
        return errs
    try:
        lo, hi = int(rs.get("min", 0)), int(rs.get("max", 3))
    except (TypeError, ValueError):
        lo, hi = 0, 3
    # 本探针专为「随机制能掷出 0 步」设计（下方固定序列含 0，末尾断言棋谱
    # 必须有 0 步跳过记录）。固定步数棋种（min==max>=1，如「红方每回合固定
    # 连走 2 步」）v 被夹在 lo..hi，永不掷出 0，该断言成了永不满足的误报，
    # 会把任何后续任务卡进「同一校验错误反复改」的死循环（P1-E 实案）。
    # 固定步数的回合节奏由实走机制保证，这里跳过；只有允许 0 步才校验。
    if lo > 0:
        return errs

    # ① 0 步预算必须是硬门禁：提示点消失 + apply_action 拒绝
    st0 = copy.deepcopy(state)
    st0["game_status"] = {"state": "playing", "winner": None,
                          "win_condition": None, "custom_rules_active": []}
    side0 = st0.get("current_turn") or "red"
    st0["turn_steps"] = {"side": side0, "allowed": 0, "used": 0, "rolled": True}
    try:
        acts = eng.legal_actions(st0, side=side0) or []
        if acts:
            errs.append(f"掷出 0 步时 legal_actions({side0}) 仍返回 {len(acts)} 个走法："
                        "行动点预算没有成为落子门禁（前端显示可走、服务端却拒绝）")
            cand = dict(acts[0]); cand["side"] = side0
            try:
                eng.apply_action(copy.deepcopy(st0), cand)
                errs.append("掷出 0 步仍能 apply_action 落子：0 步架空语义未生效")
            except Exception:
                pass
    except Exception as e:
        errs.append(f"掷出 0 步时 legal_actions 异常: {e}")

    # ② 固定掷骰序列实走一局，检查回合节奏不变量
    seq = [1, 3, 0, 2, 1, 3, 0, 1, 2, 1]
    idx = {"i": 0}
    orig = eng.mech.roll_random_steps

    def fake_roll(bs, side):
        v = seq[min(idx["i"], len(seq) - 1)]
        idx["i"] += 1
        v = max(lo, min(hi, v))
        bs["turn_steps"] = {"side": side, "allowed": v, "used": 0, "rolled": True}
        return v

    try:
        eng.mech.roll_random_steps = fake_roll
        st = eng.new_state()
        st["game_status"] = {"state": "playing", "winner": None,
                             "win_condition": None, "custom_rules_active": []}
        before_sig, same = None, 0
        for ply in range(24):
            if (st.get("game_status") or {}).get("state") == "ended":
                break
            cur = st.get("current_turn")
            ts = st.get("turn_steps") or {}
            if ts.get("side") != cur:
                errs.append(f"第 {ply} 步：current_turn={cur} 但 turn_steps.side="
                            f"{ts.get('side')}，回合归属与预算不同步")
                break
            left = eng.steps_remaining(st, cur) if hasattr(eng, "steps_remaining") else 1
            if left <= 0:
                errs.append(f"第 {ply} 步：current_turn={cur} 却剩余 0 个行动点，"
                            "current_turn 停在了不可行动方（回合调度器失效）")
                break
            acts = [a for a in (eng.legal_actions(st, side=cur) or [])
                    if isinstance(a, dict) and a.get("type") == "move"]
            if not acts:
                break
            a = dict(acts[0]); a["side"] = cur
            try:
                eng.apply_action(st, a)
            except Exception as e:
                errs.append(f"第 {ply} 步合法走法被 apply_action 拒绝: {e}")
                break
            sig = (st.get("current_turn"), ts.get("used"),
                   len(st.get("move_history") or []))
            same = same + 1 if sig == before_sig else 0
            before_sig = sig
            if same >= 2:
                errs.append(f"第 {ply} 步：局面连续 3 次未推进，出现回合死锁")
                break
        notes = [m.get("note") for m in (st.get("move_history") or [])
                 if isinstance(m, dict) and m.get("note")]
        if not any("掷出 0 步" in (n or "") for n in notes):
            errs.append("固定序列里包含 0 步，但棋谱没有任何 0 步跳过记录")
    finally:
        eng.mech.roll_random_steps = orig
    return errs

def _unit_main() -> int:
    """V4.3.0 工程侧单测（无参数运行 `python tools/selftest.py`）：
      · 反循环：同 key 199 次不截停 / 200 次才截停；写工具与编译成功清零；
      · 校验门禁：validate 失败后 finish 仍可发布（只留 compile 硬门禁）；
      · 技能库：路径穿越拒绝 / 近似去重 / 注入上限与总量上限。
    输出与构建自检同格式的单行 JSON；不触碰任何真实棋局目录。
    """
    errors: List[str] = []
    stats: Dict[str, Any] = {}
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from agent.runtime import LoopGuard, loop_dup_notice, LOOP_DUP_LIMIT_HIGH
        from agent.tools import (ToolContext, dispatch, _spawn_signature,
                                 _repeated_write_notice, _clear_write_call_counts)
        from agent.workspace import Build
        from agent import skills as SK
        from agent import prompts as PM
    except Exception as exc:
        print(json.dumps({"ok": False, "errors": [f"import 失败: {exc}"],
                          "warnings": [], "stats": {}}, ensure_ascii=False))
        return 0

    def ck(name: str, cond: bool, detail: Any = "") -> None:
        if not cond:
            errors.append(f"{name}: {detail}")

    # ── 1) 反循环精确闸：199 不截停 / 200 截停 / 写工具清零 / 不同参数免判 ──
    g = LoopGuard()
    for _ in range(199):
        g.before("read_file", {"path": "games/x/game.json"})
    ck("loop.199_not_aborted", not g.should_abort(), g.abort_reason)
    ck("loop.199_zero_abort", g.abort_reason == "")
    g.before("read_file", {"path": "games/x/game.json"})
    ck("loop.200_aborted", g.should_abort(), g.abort_reason)
    ck("loop.200_reason", "重复" in g.abort_reason, g.abort_reason)
    stats["loop_limit"] = g.dup_limit_high
    g2 = LoopGuard()
    for _ in range(20):
        g2.before("read_file", {"path": "same"})
    g2.after_tool("write_file", {"path": "x"}, "OK 已写入")
    ck("loop.write_resets", not g2.should_abort() and len(g2._counts) == 0, len(g2._counts))
    g3 = LoopGuard()
    g3.before("read_file", {"path": "a"})
    ck("loop.diff_key_free", g3.before("read_file", {"path": "b"}) is None)

    # ── 2) 校验门禁：validate 失败后 finish 仍发布 ──
    class _FakeBuild:
        def changed_files(self):
            return ["games/xiangqi/game.json"]

    try:
        from agent.runtime import AgentRuntime
        rt = AgentRuntime()
        rt.build = _FakeBuild()
        rt.game_id = "xiangqi"

        async def _fake_validate(build, game_id):
            return {"ok": False, "errors": ["故意注入的校验错误"], "warnings": []}

        async def _fake_publish(session, summary):
            rt.summary = summary

        rt._validate = _fake_validate
        rt._publish = _fake_publish
        rt.emit = lambda *a, **k: None   # 保持 selftest 只输出一行 JSON
        ctx = ToolContext(rt.build, "xiangqi")
        ctx.validate_hook = lambda: _fake_validate(rt.build, "xiangqi")
        ctx.last_compile_ok = True  # compile 硬门禁已过（唯一保留的门禁）
        ctx.rules_modified = False
        ctx.finish_hook = lambda: rt._finish(ctx, object())
        vmsg = asyncio.run(dispatch(ctx, "validate", {}))
        ck("gate.validate_reports_fail", vmsg.startswith("FAILED"), vmsg[:80])
        fmsg = asyncio.run(dispatch(ctx, "finish", {"summary": "校验失败仍交付"}))
        ck("gate.finish_after_validate_fail", fmsg.startswith("OK"), fmsg[:120])
        ck("gate.ctx_finished", ctx.finished is True, ctx.finished)
        ck("gate.published", rt.summary == "校验失败仍交付", rt.summary)
    except Exception as exc:
        ck("gate.no_exception", False, f"{type(exc).__name__}: {exc}")

    # ── 3) 技能库：路径穿越 / 去重 / 注入上限 / 总量上限 ──
    ck("skills.traversal_rejected", SK.load_skill("../../etc/passwd") == "")
    ck("skills.traversal_abs_rejected", SK.load_skill("/etc/passwd") == "")
    ck("skills.load_ok", "## 何时用" in SK.load_skill("plan-nine-dimension-diff"))
    m = SK.match_skills("把象棋改成五子棋，多维度差异")
    ck("skills.match_limit", len(m) <= SK.MAX_INJECT_SKILLS, m)
    ck("skills.match_dedup", len(m) == len(set(m)), m)
    stats["skills_matched"] = m
    allskills = SK.all_skills()
    stats["skills_total"] = len(allskills)
    ck("skills.index_loaded", SK.skills_index_lines() > 0)
    # 近似去重：同 id/name 的提案不得 ADD；全新提案在 job 成功时可 ADD（候选）
    dup = {"id": "plan-nine-dimension-diff", "name": "九维差异规划",
           "tags": ["规划"], "body": "## 何时用\n- 多维度改造先体检"}
    plan_dup = SK.plan_evolution(dup, allskills, True, True)
    ck("skills.dedup_no_add", plan_dup["op"] != "ADD", plan_dup["op"])
    fresh = {"id": "brand-new-trick", "name": "全新技巧", "tags": ["新场景"],
             "body": "## 何时用\n- 一个从未见过的独立场景\n\n## 做法\n1. 做一件独特的事"}
    plan_fresh = SK.plan_evolution(fresh, allskills, True, True)
    ck("skills.fresh_add", plan_fresh["op"] == "ADD", plan_fresh["op"])
    ck("skills.candidate_not_main", plan_fresh["candidate_only"] is True)
    # 总量上限：伪造 80 份后不得再 ADD
    fake_many = [{"id": f"fake-{i}", "name": f"技能{i}", "tags": [], "first": ""}
                 for i in range(SK.MAX_SKILLS)]
    plan_full = SK.plan_evolution(fresh, fake_many, True, True)
    ck("skills.max_no_add", plan_full["op"] != "ADD", plan_full["op"])
    # 体积上限：>120 行拒绝
    big = {"id": "oversize-skill", "body": "x\n" * 130}
    ck("skills.size_reject", SK.plan_evolution(big, allskills, True, True)["op"] == "DOWNVOTE")

    # ── 4) V4.4.0 决策①：默认派工 + 小改例外（契约 §3①，SYSTEM_CORE 措辞）──
    core = PM.SYSTEM_CORE
    ck("v440.core_dispatch_required",
       "必须先 spawn_workers 派工" in core and "跨 ≥2 个规则分区" in core,
       "缺『必须先 spawn_workers 派工 / 跨 ≥2 个规则分区』")
    ck("v440.core_two_categories",
       "board.topology/visual" in core and "goal/effects" in core and "≥2 类" in core,
       "缺『≥2 类写点』判据")
    ck("v440.core_only_moderate",
       "语义消歧 → 派工拆分 → 集成工人回报 → compile_rules → finish" in core,
       "缺主理人职责链")
    ck("v440.core_small_edit_exception",
       "小改例外" in core and "仅改单个分区的单个写点" in core,
       "缺小改例外白名单")

    # ── 5) V4.4.0 决策③：缺 path 返回可自愈 ERROR，不抛 KeyError（契约 §2.4）──
    # 用不落盘的空 ctx：前置校验在 _dispatch 之前返回，绝不触碰 build。
    nctx = ToolContext(object(), "xiangqi")
    for _tool in ("write_file", "edit_file", "delete_file", "read_file"):
        for _args in ({}, {"path": ""}, {"path": "   "}):
            _msg = asyncio.run(dispatch(nctx, _tool, _args))
            ck(f"v440.missing_path.{_tool}",
               isinstance(_msg, str) and _msg.startswith("ERROR:")
               and "缺" in _msg and "path" in _msg
               and "games/xiangqi/game.json" in _msg
               and "请用正确 path 重试" in _msg
               and "KeyError" not in _msg,
               f"{_tool} {_args} -> {_msg[:120]}")

    # ── 6) V4.4.0 决策②：技能双通道（主理人摘要非空 + worker 全文注入非空）──
    sysp = PM.system_prompt()
    ck("v440.dual_channel_summary",
       "技能库索引" in sysp and len([l for l in sysp.splitlines() if l.strip().startswith("- [")]) >= 10,
       sysp[-200:])
    # worker 全文注入依赖技能命中；显式给一个确定存在的技能 id 保证非空
    wtp2 = PM.worker_task_prompt("改造", ["games/xiangqi/game.json"],
                                 skill_ids=["plan-nine-dimension-diff"])
    ck("v440.dual_channel_worker_full",
       "相关技能" in wtp2 and "plan-nine-dimension-diff" in wtp2
       and "何时用" in SK.load_skill("plan-nine-dimension-diff"),
       wtp2[:120])
    # 索引新格式（`- [id] 名称：when；技巧`）须兼容：id 照常解析、整行正文（含技巧）保留
    _mentry = SK._INDEX_ENTRY.match("- [demo-id] 名称：when 条件；一句核心技巧要点")
    ck("v440.index_tip_format_compatible",
       bool(_mentry) and _mentry.group(1) == "demo-id"
       and "when 条件；一句核心技巧要点" in _mentry.group(2),
       _mentry.groups() if _mentry else None)

    # ── 7) V4.4.6 版本四处同步（契约 §5）──
    try:
        _main_src = (Path(root) / "main.py").read_text(encoding="utf-8")
        _html_src = (Path(root) / "static/index.html").read_text(encoding="utf-8")
        _js_src = (Path(root) / "static/app.js").read_text(encoding="utf-8")
        ck("v446.version_main", 'APP_VERSION = "4.4.6"' in _main_src)
        ck("v446.version_html_title", "v4.4.6" in _html_src)
        ck("v446.version_html_footer", "v4.4.6 · agent driven" in _html_src)
        ck("v446.version_js", "<b>v4.4.6</b>" in _js_src)
        ck("v446.version_no_stale",
           all(_v not in _s for _v in ("4.4.5", "4.4.4", "4.4.3", "4.4.2", "4.4.1",
                                       "4.4.0", "4.3.0")
               for _s in (_main_src, _html_src, _js_src)))
    except Exception as exc:
        ck("v446.version_read", False, f"{type(exc).__name__}: {exc}")

    # ── 8) V4.4.1 强提示：随 n 分级 / 无诱导词 / 阈值不降 / 自由度不变（契约 §2）──
    n4, n10, n50 = loop_dup_notice(4), loop_dup_notice(10), loop_dup_notice(50)
    ck("v441.three_tiers_distinct", len({n4, n10, n50}) == 3, (n4, n10, n50))
    ck("v441.tier4_gentle",
       "重复 4 次" in n4 and "换参数" in n4 and "禁止" not in n4, n4)
    ck("v441.tier10_explicit",
       "重复 10 次" in n10 and "结果不变" in n10 and "finish" in n10
       and "禁止" not in n10, n10)
    ck("v441.tier50_hard",
       "重复 50 次" in n50 and "禁止" in n50 and "compile_rules" in n50
       and "终止本轮" in n50, n50)
    ck("v441.escalating_length", len(n4) < len(n10) < len(n50),
       (len(n4), len(n10), len(n50)))
    ck("v441.immediate_from_tier10",
       "立即" not in n4 and "现在就" not in n4
       and "立即" in n10 and "现在就" not in n10
       and "现在就" in n50, "keyword")
    # 诱导词清零：三档文案 + 缓存淘汰分支的 hint 都不得安抚模型继续重试
    for _tag, _txt in (("t4", n4), ("t10", n10), ("t50", n50)):
        ck(f"v441.no_induce.{_tag}",
           all(w not in _txt for w in ("不阻断", "非错误", "正常返回")), _txt)
    ck("v441.core_eval_no_repeat",
       "eval_rule 同一表达式结果不变时不要重复调用" in PM.SYSTEM_CORE
       and "立即 compile_rules 或 finish" in PM.SYSTEM_CORE
       and "重复探测不会改变结果" in PM.SYSTEM_CORE,
       "缺 SYSTEM_CORE 的 eval_rule 重复探测禁令")
    # 阈值不降 + Guard 实链路注入强提示（三档都命中返回体）
    ck("v441.threshold_200", LOOP_DUP_LIMIT_HIGH == 200, LOOP_DUP_LIMIT_HIGH)
    gh = LoopGuard()
    seen = {}
    for i in range(1, 61):
        _r = gh.before("eval_rule", {"expr": "len(legal_moves(piece_at[0,10]))"})
        if _r is not None:
            seen[i] = json.loads(_r)
    ck("v441.dup_ok_true_fields",
       seen[4].get("ok") is True and seen[4].get("duplicate") is True
       and seen[4].get("loop_guard") is True and bool(seen[4].get("notice")), seen[4])
    ck("v441.guard_tier_notices",
       seen[4]["notice"] == n4 and seen[10]["notice"] == n10
       and seen[60]["notice"] == loop_dup_notice(60), "tier notice mismatch")
    ck("v441.no_induce.hint",
       all(w not in seen[4].get("hint", "") for w in ("不阻断", "非错误", "正常返回")), seen[4])
    ck("v441.no_abort_under_200", not gh.should_abort(), gh.abort_reason)
    # 缓存命中分支：notice 覆盖旧值、保留原 value
    gc = LoopGuard()
    gc.before("eval_rule", {"expr": "E"})
    gc.after("eval_rule", {"expr": "E"},
             json.dumps({"ok": True, "value": 7, "notice": "旧提示"}, ensure_ascii=False))
    for _ in range(2, 11):
        cached_r = gc.before("eval_rule", {"expr": "E"})
    jc = json.loads(cached_r)
    ck("v441.cached_notice_overridden",
       jc.get("notice") == n10 and jc.get("value") == 7
       and jc.get("duplicate") is True and jc.get("loop_guard") is True, jc)
    # 自由度红线：强提示不阻断写工具，写工具/编译成功仍清零；不同参数不判重复
    ck("v441.write_never_blocked", gh.before("write_file", {"path": "x"}) is None)
    gh.after_tool("write_file", {"path": "x"}, "OK 已写入")
    ck("v441.write_resets",
       not gh.should_abort() and len(gh._counts) == 0, len(gh._counts))
    gd = LoopGuard()
    gd.before("eval_rule", {"expr": "a"})
    ck("v441.diff_param_no_dup", gd.before("eval_rule", {"expr": "b"}) is None)
    gn = LoopGuard()
    gn.before("read_file", {"path": "a"})
    gn.note_check("compile_rules")
    ck("v441.compile_resets", len(gn._counts) == 0, len(gn._counts))
    stats["dup_notice_tier_lengths"] = [len(n4), len(n10), len(n50)]

    # ── 9) V4.4.2 两个软提示（契约 §2/§3）：不 abort / 不阻断 / 不误杀 ──
    try:
        # ① 重复派工提示出现且不阻断（spawn_hook 仍被调用）
        scalls = {"n": 0}

        async def _spawn_hook(tasks):
            scalls["n"] += 1
            return [{"id": f"w{scalls['n']}", "ok": True}]

        sctx = ToolContext(object(), "xiangqi", role="orchestrator")
        sctx.spawn_hook = _spawn_hook
        task_a = {"goal": "改 board.topology 与 defs 分区", "files": ["games/xiangqi/game.json"]}
        r1 = asyncio.run(dispatch(sctx, "spawn_workers", {"tasks": [task_a]}))
        r2 = asyncio.run(dispatch(sctx, "spawn_workers", {"tasks": [task_a]}))
        ck("v442.spawn_dup_notice",
           "本轮已派过相同文件/分区的工人" in r2
           and "本轮已派过相同文件/分区的工人" not in r1, (r1, r2))
        ck("v442.spawn_not_blocked", scalls["n"] == 2 and sctx.dispatched is True, scalls)
        ck("v442.spawn_sig_dedup", len(sctx.spawned_signatures) == 1, sctx.spawned_signatures)

        # ② 不同文件签名不误报 + 签名稳定（不依赖 goal 措辞）
        ck("v442.sig_stable",
           _spawn_signature({"goal": "改 board 与 defs", "files": ["b.py", "a.py"]})
           == _spawn_signature({"goal": "这次重写 defs 和 board，措辞完全不同",
                                "files": ["a.py", "b.py"]}))
        ck("v442.sig_diff_files",
           _spawn_signature(task_a)
           != _spawn_signature({"goal": "改 board.topology 与 defs 分区",
                                "files": ["games/xiangqi/plugins/other.py"]}))
        task_b = {"goal": "改 effects 与 ai 分区", "files": ["games/xiangqi/plugins/other.py"]}
        r3 = asyncio.run(dispatch(sctx, "spawn_workers", {"tasks": [task_b]}))
        ck("v442.spawn_diff_no_notice", "本轮已派过相同文件/分区的工人" not in r3, r3)
        ck("v442.spawn_diff_sig_added", len(sctx.spawned_signatures) == 2,
           sctx.spawned_signatures)

        # ③ 同参写调用提示分级（2/5/20）
        wctx = ToolContext(object(), "xiangqi")
        wargs = {"path": "goal.win", "value": "x"}
        notices = [_repeated_write_notice(wctx, "patch_rules", wargs) for _ in range(20)]
        ck("v442.write_first_empty", notices[0] == "", notices[0])
        ck("v442.write_tier_gentle",
           "重复 2 次" in notices[1] and "确认" in notices[1], notices[1])
        ck("v442.write_tier_explicit",
           "重复 5 次" in notices[4] and "立即停止" in notices[4]
           and "禁止" not in notices[4], notices[4])
        ck("v442.write_tier_hard",
           "重复 20 次" in notices[19] and "禁止" in notices[19]
           and "预算" in notices[19], notices[19])
        ck("v442.write_tiers_distinct", len({notices[1], notices[4], notices[19]}) == 3)
        ck("v442.threshold_still_200", LOOP_DUP_LIMIT_HIGH == 200, LOOP_DUP_LIMIT_HIGH)

        # ④ 不同参写调用不累积；非写工具不计数
        dctx = ToolContext(object(), "xiangqi")
        e1 = _repeated_write_notice(dctx, "patch_rules", {"path": "goal.win", "value": 1})
        e2 = _repeated_write_notice(dctx, "patch_rules", {"path": "goal.win", "value": 2})
        e3 = _repeated_write_notice(dctx, "patch_rules", {"path": "board.size", "value": 1})
        nw = _repeated_write_notice(dctx, "read_file", {"path": "x"})
        ck("v442.write_diff_args_independent", e1 == "" and e2 == "" and e3 == "" and nw == "",
           (e1, e2, e3, nw))
        ck("v442.write_diff_args_counts", len(dctx.write_call_counts) == 3,
           dctx.write_call_counts)

        # ⑤ 编译成功清零（真实 build + 合法 game.json 端到端）
        broot = Path(tempfile.mkdtemp(prefix="v442-unit-"))
        bld = Build("v442", broot)
        bld.base_hashes = {}
        bld.write("games/xiangqi/game.json",
                  (Path(root) / "games/xiangqi/game.json").read_text(encoding="utf-8"))
        cctx = ToolContext(bld, "xiangqi", allowed_files=["games/xiangqi/game.json"])
        for _ in range(5):
            _repeated_write_notice(cctx, "patch_rules", {"path": "goal.win", "value": 1})
        ck("v442.pre_compile_count", len(cctx.write_call_counts) == 1, cctx.write_call_counts)
        cmsg = asyncio.run(dispatch(cctx, "compile_rules", {}))
        ck("v442.compile_ok", cctx.last_compile_ok is True, cmsg[:140])
        ck("v442.compile_clears", cctx.write_call_counts == {}, cctx.write_call_counts)
        # clear helper 直接清零（编译成功以外的等价入口也守约）
        _repeated_write_notice(cctx, "patch_rules", {"path": "goal.win", "value": 1})
        _repeated_write_notice(cctx, "patch_rules", {"path": "goal.win", "value": 1})
        _clear_write_call_counts(cctx)
        ck("v442.clear_helper", cctx.write_call_counts == {}, cctx.write_call_counts)

        # ⑥ 写工具仍正常落盘（返回非 ERROR），且第 2 次同参追加提示（真实 build）
        pctx = ToolContext(bld, "xiangqi", allowed_files=["games/xiangqi/game.json"])
        p1 = asyncio.run(dispatch(pctx, "patch_rules", {"path": "meta.name", "value": "落盘测试"}))
        p2 = asyncio.run(dispatch(pctx, "patch_rules", {"path": "meta.name", "value": "落盘测试"}))
        _landed = json.loads(bld.read("games/xiangqi/game.json"))
        ck("v442.write_not_blocked", p1.startswith("OK") and p2.startswith("OK"), (p1, p2))
        ck("v442.write_no_error", "ERROR" not in p1 and "ERROR" not in p2, (p1, p2))
        ck("v442.write_persisted",
           _landed.get("meta", {}).get("name") == "落盘测试",
           _landed.get("meta", {}).get("name"))
        ck("v442.write_notice_appended",
           "同一写调用（patch_rules）本轮已重复 2 次" in p2, p2)

        # ⑦ 提示无诱导词（三档写提示 + 派工提示）
        for _i, _t in enumerate((notices[1], notices[4], notices[19], r2)):
            ck(f"v442.no_induce.{_i}",
               all(w not in _t for w in ("不阻断", "非错误", "正常返回")), _t[:140])
        stats["v442_written_tiers"] = [len(notices[1]), len(notices[4]), len(notices[19])]
        stats["v442_spawn_signatures"] = list(sctx.spawned_signatures)
    except Exception as exc:
        ck("v442.no_exception", False, f"{type(exc).__name__}: {exc}")

    # ── 10) V4.4.3 P0 消除循环误报 + P1 堵「完成≠正确」（契约 §2/§3）──
    try:
        import agent.runtime as _rt
        from agent.runtime import EvalRuleGovernor

        # P0：子闸阈值与主闸同量级（不再用 3/10/40/60 误伤正常改造）
        ck("v443.eval_thresholds_relaxed",
           _rt.EVAL_RULE_DUP_STREAK == 20 and _rt.EVAL_RULE_SOFT_STREAK == 50
           and _rt.EVAL_RULE_HARD_STREAK == 200 and _rt.EVAL_RULE_TOTAL_QUOTA == 240
           and _rt.VALIDATE_LOOP_THRESHOLD == 20,
           (_rt.EVAL_RULE_DUP_STREAK, _rt.EVAL_RULE_SOFT_STREAK,
            _rt.EVAL_RULE_HARD_STREAK, _rt.EVAL_RULE_TOTAL_QUOTA,
            _rt.VALIDATE_LOOP_THRESHOLD))
        ck("v443.dup_below_soft", _rt.EVAL_RULE_DUP_STREAK < _rt.EVAL_RULE_SOFT_STREAK)
        # 第 3 次同参求值不再被判重复（旧阈值 3 会短路）——正常改造不被误伤
        _g = EvalRuleGovernor()
        _same = {"expr": {"var": "p"}}
        for _i in range(3):
            _r = _g.after(_same, _g.before(_same) or json.dumps(
                {"ok": True, "value": 1}))
        ck("v443.no_false_dup_at_3", "duplicate" not in json.loads(_r) and _g.dup_streak == 3,
           _r)

        # P1：语义致命错误追踪（报出置位 / duplicate 不清除 / 真成功清除 / 非 eval 不动）
        _ar = _rt.AgentRuntime()
        _ar.unresolved_semantic = ""
        _ar._track_semantic_error("eval_rule", json.dumps(
            {"ok": False, "error": "[E_REF_UNRESOLVED] var 4 不存在"}))
        ck("v443.semantic_set_on_ref", "E_REF_UNRESOLVED" in _ar.unresolved_semantic,
           _ar.unresolved_semantic)
        _ar._track_semantic_error("eval_rule", json.dumps(
            {"ok": True, "duplicate": True, "value": 1}))
        ck("v443.semantic_not_cleared_by_dup", bool(_ar.unresolved_semantic))
        _ar._track_semantic_error("patch_rules", "OK")
        ck("v443.semantic_not_cleared_by_write", bool(_ar.unresolved_semantic))
        _ar._track_semantic_error("eval_rule", json.dumps({"ok": True, "value": 42}))
        ck("v443.semantic_cleared_on_success", _ar.unresolved_semantic == "",
           _ar.unresolved_semantic)
        _ar._track_semantic_error("eval_rule", json.dumps(
            {"ok": False, "error": "[E_PRIMITIVE_UNKNOWN] bind"}))
        ck("v443.semantic_set_on_primitive", "E_PRIMITIVE_UNKNOWN" in _ar.unresolved_semantic,
           _ar.unresolved_semantic)
        ck("v443.prompt_semantic_gate",
           "E_REF_UNRESOLVED" in PM.SYSTEM_CORE and "自称完成不算数" in PM.SYSTEM_CORE)

        # V4.4.4 回归（V4.4.5 保留：语义致命码未改）：精确三类 + E_COMBINATION_INVALID 置位/清除 + 防误杀
        _fatal = _rt.AgentRuntime.SEMANTIC_FATAL_CODES
        ck("v444.fatal_codes_exact",
           len(_fatal) == 3 and set(_fatal) == {
               "E_REF_UNRESOLVED", "E_PRIMITIVE_UNKNOWN", "E_COMBINATION_INVALID"},
           _fatal)
        # B：E_COMBINATION_INVALID 报出即置位；真正成功求值（非 duplicate）才清空
        _ar.unresolved_semantic = ""
        _ar._track_semantic_error("eval_rule", json.dumps(
            {"ok": False, "error": "[E_COMBINATION_INVALID] piece_at 给了 2 个参数"}))
        ck("v444.combination_invalid_set", bool(_ar.unresolved_semantic),
           _ar.unresolved_semantic)
        _ar._track_semantic_error("eval_rule", json.dumps(
            {"ok": True, "value": 7, "applied": "piece_at"}))
        ck("v444.combination_cleared_on_success", _ar.unresolved_semantic == "",
           _ar.unresolved_semantic)
        # C：非致命码（E_SCHEMA_TYPE）不置位，防止「精确扩三类」漂移成扩到全部错误码
        _ar.unresolved_semantic = ""
        _ar._track_semantic_error("eval_rule", json.dumps(
            {"ok": False, "error": "[E_SCHEMA_TYPE] 某字段类型错"}))
        ck("v444.non_fatal_not_flagged", _ar.unresolved_semantic == "",
           _ar.unresolved_semantic)
        stats["v444_semantic_fatal_codes"] = list(_fatal)

        stats["v443_eval_thresholds"] = [_rt.EVAL_RULE_DUP_STREAK,
                                         _rt.EVAL_RULE_SOFT_STREAK,
                                         _rt.EVAL_RULE_HARD_STREAK,
                                         _rt.EVAL_RULE_TOTAL_QUOTA]
    except Exception as exc:
        ck("v443.no_exception", False, f"{type(exc).__name__}: {exc}")

    # ── 11) V4.4.5 `$` 前缀键参与求值 + 提示词契约（契约 §2/§6）──
    try:
        # 表达式 API 只在本分支局部 import，不改文件头
        from core.lang.expr import ExprCtx, compile_expr
        from core.lang.runtime import Env

        # A：`$` 键值参与求值，bind n=3 得 {"$lives": 2}（不是表达式对象）
        _v445_errs = []
        _v445_ctx = ExprCtx(_v445_errs, {}, mode="read", locals_=("n",))
        _v445_node = compile_expr({"$lives": {"-": [{"var": "n"}, 1]}},
                                  _v445_ctx, "v445.lives", mode="read")
        _v445_val = _v445_node(Env({"n": 3}))
        stats["v445_dollar_key_eval"] = _v445_val
        _v445_is_dict = isinstance(_v445_val, dict)
        ck("v445.dollar_key_eval",
           _v445_is_dict and _v445_val == {"$lives": 2}
           and type(_v445_val["$lives"]) is int
           and not any(callable(v) for v in _v445_val.values()),
           (repr(_v445_val), _v445_errs))
        ck("v445.compile_no_errors", not _v445_errs, _v445_errs)
        # B：键名原样保留（`$` 只标记键名，不剥离）
        ck("v445.dollar_key_name_kept",
           _v445_is_dict and list(_v445_val.keys()) == ["$lives"],
           repr(_v445_val))
        # C：`$` 作为值/变量名时路径语义不变（不依赖完整 game）
        _v445_ctx2 = ExprCtx([], {}, mode="read")
        _v445_literal = compile_expr("$side", _v445_ctx2, "v445.side")(Env({}))
        _v445_var = compile_expr({"var": "$side"}, _v445_ctx2, "v445.var")(
            Env({"$side": "red"}))
        ck("v445.dollar_value_macro_unchanged",
           _v445_literal == "$side" and _v445_var == "red",
           (_v445_literal, _v445_var))
        # D：提示词三处（按名传参示例 / $ 键语义 / finish 三码）
        _v445_core = PM.SYSTEM_CORE
        ck("v445.prompt_named_arg_example",
           '{"piece_at": {"pos":' in _v445_core,
           "缺单参数算子数组型值按名传参示例")
        ck("v445.prompt_dollar_key_semantics",
           "$ 仅标记键名" in _v445_core and "其值照常参与求值" in _v445_core,
           "缺 $ 键语义表述")
        ck("v445.prompt_finish_gate_three_codes",
           all(_code in _v445_core for _code in (
               "E_REF_UNRESOLVED", "E_PRIMITIVE_UNKNOWN", "E_COMBINATION_INVALID")),
           "finish 门禁三码不全")
    except Exception as exc:
        ck("v445.no_exception", False, f"{type(exc).__name__}: {exc}")

    # ── 12) V4.4.6 回归：分档 / 升档 / 进展感知 / 缓存失效 / 双重护栏 / 草稿 / 分档协议 ──
    try:
        from agent.complexity import (BudgetPolicy, ComplexityEstimate,
                                      DUP_LIMIT_BY_TIER, TIER_INDEX,
                                      dup_limit_for_tier, escalate,
                                      estimate_complexity, policy_for_tier)
        from agent.runtime import (clear_resume_draft, find_resume_draft,
                                   save_staging_draft)
        import shutil

        _v446_game = json.loads(
            (Path(root) / "games/xiangqi/game.json").read_text(encoding="utf-8"))
        _v446_cmds = (
            "把红方兵改名为超级兵",
            "棋盘改19×19",
            "把象棋改成飞行棋",
            "把象棋改成军棋，要包含所有棋子走法和吃子规则",
        )
        _v446_est = [estimate_complexity(c, {}, _v446_game) for c in _v446_cmds]
        _v446_tiers = [e.tier for e in _v446_est]
        stats["v446_complexity_tier"] = _v446_tiers
        stats["v446_complexity_score"] = [e.score for e in _v446_est]

        # A：分档 + 可解释信号 + 四档 BudgetPolicy 契约
        ck("v446.tier_small", _v446_tiers[0] == "small", _v446_tiers)
        ck("v446.tier_board", _v446_tiers[1] in ("small", "medium"), _v446_tiers)
        ck("v446.tier_convert", _v446_tiers[2] in ("large", "overhaul")
           and TIER_INDEX[_v446_tiers[2]] > TIER_INDEX["small"], _v446_tiers)
        ck("v446.tier_overhaul", _v446_tiers[3] == "overhaul", _v446_tiers)
        ck("v446.signals_explainable",
           all(isinstance(e.signals, list) and e.signals
               and all(isinstance(s, dict) and {"name", "weight", "detail"} <= set(s)
                       and isinstance(s["weight"], int) and isinstance(s["detail"], str)
                       for s in e.signals)
               for e in _v446_est), [e.signals for e in _v446_est])
        _v446_small_p = policy_for_tier("small")
        _v446_overhaul_p = policy_for_tier("overhaul")
        ck("v446.budget_small_baseline",
           isinstance(_v446_small_p, BudgetPolicy)
           and (_v446_small_p.hard_budget, _v446_small_p.max_steps,
                _v446_small_p.eval_quota, _v446_small_p.max_worker_steps,
                _v446_small_p.max_workers) == (360, 300, 240, 12, 4)
           and _v446_small_p.tier == "small", _v446_small_p)
        ck("v446.budget_overhaul",
           isinstance(_v446_overhaul_p, BudgetPolicy)
           and (_v446_overhaul_p.hard_budget, _v446_overhaul_p.max_steps,
                _v446_overhaul_p.eval_quota, _v446_overhaul_p.max_worker_steps,
                _v446_overhaul_p.max_workers) == (900, 750, 600, 24, 4)
           and _v446_overhaul_p.tier == "overhaul", _v446_overhaul_p)
        _v446_policies = [policy_for_tier(t)
                          for t in ("small", "medium", "large", "overhaul")]
        ck("v446.budget_matches_tier",
           all(isinstance(e.budget, BudgetPolicy)
               and e.budget == policy_for_tier(e.tier) for e in _v446_est))
        ck("v446.budget_monotonic",
           all(a.hard_budget <= b.hard_budget and a.max_steps <= b.max_steps
               and a.eval_quota <= b.eval_quota
               and a.max_worker_steps <= b.max_worker_steps
               for a, b in zip(_v446_policies, _v446_policies[1:])),
           _v446_policies)

        # B：单调升档 + 零写入不回退 + dup_limit 单调不降
        _v446_esc = escalate(_v446_est[0], {"changed_files": 40, "touched_sections": 6,
                                            "defs_delta": 30, "spawn_count": 3})
        stats["v446_escalated_tier"] = _v446_esc.tier
        ck("v446.escalate_up", TIER_INDEX[_v446_esc.tier] > TIER_INDEX["small"], _v446_esc)
        _v446_no_back = escalate(ComplexityEstimate(tier=_v446_esc.tier, score=100,
                                                    budget=_v446_esc), {})
        ck("v446.escalate_no_regress", _v446_no_back == _v446_esc, _v446_no_back)
        _v446_limits = [dup_limit_for_tier(t)
                        for t in ("small", "medium", "large", "overhaul")]
        stats["v446_dup_limits"] = _v446_limits
        ck("v446.dup_limit_monotonic",
           _v446_limits == [200, 240, 320, 400]
           and all(x <= y for x, y in zip(_v446_limits, _v446_limits[1:]))
           and DUP_LIMIT_BY_TIER["small"] == 200
           and dup_limit_for_tier("unknown") == 200, _v446_limits)

        # C：进展感知三态（30 次不 abort / 200 次零进展 abort / 写后清零再 50 次不 abort）
        _v446_key = {"path": "games/xiangqi/game.json"}
        _g30 = LoopGuard()
        for _ in range(30):
            _g30.before("read_file", _v446_key)
        _s30 = _g30.snapshot()
        ck("v446.progress_30_not_aborted", not _g30.should_abort(), _g30.abort_reason)
        ck("v446.snapshot_new_fields",
           "no_progress_streak" in _s30 and "progress_epoch" in _s30
           and "readonly_total" in _s30 and "loop_dup_limit_high" in _s30
           and "dup_blocked" in _s30 and "aborted" in _s30
           and _s30["no_progress_streak"] == 30 and _s30["progress_epoch"] >= 1, _s30)
        _g200 = LoopGuard()
        for _ in range(200):
            _g200.before("read_file", _v446_key)
        ck("v446.progress_200_aborted", _g200.should_abort(), _g200.abort_reason)
        _gwrite = LoopGuard()
        for _ in range(50):
            _gwrite.before("read_file", _v446_key)
        _gwrite.after_tool("write_file", _v446_key, "OK 已写入")
        ck("v446.progress_write_resets", _gwrite.no_progress_streak == 0
           and _gwrite.progress_epoch >= 1, _gwrite.snapshot())
        for _ in range(50):
            _gwrite.before("read_file", _v446_key)
        ck("v446.progress_after_write_50_no_abort",
           not _gwrite.should_abort() and _gwrite.no_progress_streak == 50,
           _gwrite.snapshot())

        # D：缓存写后失效（on_progress / after_tool 成功分支）
        _gcache = LoopGuard()
        _gcache.after("read_file", _v446_key, '{"ok":true}')
        ck("v446.cache_populated", len(_gcache._cache) > 0, _gcache._cache)
        _gcache.on_progress()
        ck("v446.cache_invalidated_on_progress",
           len(_gcache._cache) == 0 and _gcache._cache_bytes == 0, _gcache._cache)
        _gcache.after("read_file", _v446_key, '{"ok":true}')
        _gcache.after_tool("write_file", _v446_key, "OK")
        ck("v446.cache_invalidated_on_write", len(_gcache._cache) == 0, _gcache._cache)

        # E：eval_rule 双重护栏统一（关闭第 4 次缓存短路；写工具永不 abort）
        _geval = LoopGuard()
        _geval.after("eval_rule", {"expr": "E"}, '{"ok":true,"value":1}')
        _eval_rets = [_geval.before("eval_rule", {"expr": "E"}, cache_shortcut=False)
                      for _ in range(10)]
        ck("v446.eval_no_cache_shortcut",
           all(r is None for r in _eval_rets) and _geval.dup_blocked == 0
           and len(_geval._cache) > 0, _eval_rets)
        for _ in range(10):
            _geval.before("write_file", {"path": "x"})
        ck("v446.eval_write_never_aborted",
           _geval.aborted is False and _geval.dup_blocked == 0,
           (_geval.aborted, _geval.dup_blocked))

        # F：草稿留存可续跑（staging 隔离 + meta.json + path + clear）
        _v446_stage = Path(tempfile.mkdtemp(prefix="v446-unit-stage-"))
        _v446_broot = Path(tempfile.mkdtemp(prefix="v446-unit-build-"))
        try:
            (_v446_broot / "games" / "xiangqi").mkdir(parents=True, exist_ok=True)
            (_v446_broot / "games" / "xiangqi" / "game.json").write_text(
                json.dumps(_v446_game, ensure_ascii=False), encoding="utf-8")
            _dst = save_staging_draft(_v446_broot, job_id="v446-job",
                                      game_id="xiangqi", command="草稿续跑单测",
                                      state="error", error="unit-test",
                                      staging_dir=_v446_stage)
            _meta_p = _v446_stage / "v446-job" / "meta.json"
            ck("v446.draft_meta_exists", _dst is not None and _meta_p.is_file(), _dst)
            _draft = find_resume_draft("xiangqi", staging_dir=_v446_stage)
            stats["v446_resume_draft_found"] = bool(_draft and _draft.get("path"))
            ck("v446.draft_resume_found",
               isinstance(_draft, dict)
               and _draft.get("path") == str(_v446_stage / "v446-job")
               and (Path(_draft["path"]) / "games" / "xiangqi" / "game.json").is_file()
               and _draft.get("game_id") == "xiangqi" and _draft.get("state") == "error",
               _draft)
            ck("v446.draft_other_game_ignored",
               find_resume_draft("other_game", staging_dir=_v446_stage) is None)
            clear_resume_draft("v446-job", staging_dir=_v446_stage)
            ck("v446.draft_cleared",
               find_resume_draft("xiangqi", staging_dir=_v446_stage) is None)
        finally:
            shutil.rmtree(_v446_stage, ignore_errors=True)
            shutil.rmtree(_v446_broot, ignore_errors=True)

        # G：提示词按规模分档
        _p_small = PM.scale_protocol("small")
        _p_large = PM.scale_protocol("large")
        _p_over = PM.scale_protocol("overhaul")
        stats["v446_scale_protocol_len"] = [len(_p_small), len(_p_large), len(_p_over)]
        ck("v446.scale_small_empty", _p_small == "", _p_small)
        ck("v446.scale_overhaul_positive",
           bool(_p_over) and "spawn_workers" in _p_over and " impacts " in _p_over
           and "compile_rules" in _p_over and "finish" in _p_over, _p_over[:120])
        ck("v446.scale_large_positive",
           bool(_p_large) and "spawn_workers" in _p_large, _p_large[:120])
        ck("v446.scale_protocol_accepts_estimate",
           PM.scale_protocol(_v446_est[0]) == "" and bool(PM.scale_protocol(_v446_est[3])),
           "estimate input")
    except Exception as exc:
        ck("v446.no_exception", False, f"{type(exc).__name__}: {exc}")

    stats["errors"] = len(errors)
    print(json.dumps({"ok": not errors, "errors": errors, "warnings": [],
                      "stats": stats}, ensure_ascii=False))
    return 0


def main() -> int:
    # V4.3.0：无参数 = 运行工程侧单测（构建自检始终带 build_root 参数，互不影响）。
    if len(sys.argv) < 2 or str(sys.argv[1]).startswith("--unit"):
        return _unit_main()
    root = Path(sys.argv[1]).resolve()
    game_id = sys.argv[2] if len(sys.argv) > 2 else "xiangqi"
    plies = int(sys.argv[3]) if len(sys.argv) > 3 else MAX_PLIES_DEFAULT

    sys.path.insert(0, str(root))
    errors, warnings = [], []
    stats = {}

    try:
        from core.engine import load_engine, load_manifest
    except Exception as e:
        print(json.dumps({"ok": False, "errors": [f"导入 core.engine 失败: {e}"],
                          "warnings": [], "stats": {}}, ensure_ascii=False))
        return 0

    gdir = root / "games" / game_id
    manifest = load_manifest(game_id, root)
    caps = _caps(manifest)
    stats["capabilities"] = caps
    files = manifest.get("config_files") or ["board", "pieces_red", "pieces_black", "rules", "ui_config"]
    configs = {}
    for name in files:
        p = gdir / "configs" / f"{name}.json"
        if p.exists():
            try:
                configs[name] = json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                errors.append(f"配置 {name}.json 解析失败: {e}")
    init = gdir / "configs" / "initial" / "board_state.json"
    if init.exists():
        try:
            configs["initial_board_state"] = json.loads(init.read_text(encoding="utf-8"))
        except Exception as e:
            errors.append(f"初始局面解析失败: {e}")

    if errors:
        print(json.dumps({"ok": False, "errors": errors, "warnings": warnings, "stats": stats},
                         ensure_ascii=False))
        return 0

    try:
        eng = load_engine(game_id, root, configs)
    except Exception:
        errors.append("引擎加载失败:\n" + traceback.format_exc(limit=4))
        print(json.dumps({"ok": False, "errors": errors, "warnings": warnings, "stats": stats},
                         ensure_ascii=False))
        return 0

    try:
        state = eng.new_state()
    except Exception:
        errors.append("new_state() 失败:\n" + traceback.format_exc(limit=4))
        print(json.dumps({"ok": False, "errors": errors, "warnings": warnings, "stats": stats},
                         ensure_ascii=False))
        return 0

    # ── 机制行为探针：声明连走 N 步就实走一步验证（静态校验抓不到）──
    if not errors:
        errors.extend(_probe_turn_mechanism(eng, state, configs))
    # ── 回合节奏探针：行动点门禁 / 换手结算 / 0 步架空（静态校验抓不到）──
    if not errors:
        errors.extend(_probe_turn_rhythm(eng, state, configs))

    # ── 结构不变量 ──
    if not isinstance(state, dict) or "pieces" not in state:
        errors.append("new_state() 必须返回含 pieces 的 dict")
    else:
        w = int(state.get("board", {}).get("width") or manifest.get("width") or 0)
        h = int(state.get("board", {}).get("height") or manifest.get("height") or 0)
        stats["initial_pieces"] = len(state["pieces"])
        stats["board"] = [w, h]
        if w and h:
            for p in state["pieces"]:
                pos = p.get("position") or []
                if len(pos) != 2 or not (0 <= pos[0] < w and 0 <= pos[1] < h):
                    errors.append(f"棋子 {p.get('id')} 坐标越界: {pos}")
                    break

    # ── V420 §7：声明式棋盘拓扑/视觉合法性校验 ──
    # 与 agent.validate.check_topology 共用 core.topology 纯校验器；旧棋种没有
    # topology/visual 分区时直接放行（返回空），保证五棋种快照零回归。
    try:
        from core.topology import check_board_topology as _chk_topo
        _tgp = gdir / "game.json"
        if _tgp.exists():
            _tg = json.loads(_tgp.read_text(encoding="utf-8"))
            _te, _tw = _chk_topo(_tg, manifest)
            errors.extend(_te)
            warnings.extend(_tw)
    except Exception as e:
        errors.append(f"拓扑校验失败: {e}")

    # ── 开局硬校验（ENG-P0-022）：没有任何合法动作 / 开局即终局 / goal 里的语义错误 ──
    # 四条都跑（不互相短路）：C2 黑白棋草稿里「开局无动作」和「开局即终局」同时成立，
    # 两条都报出来，Agent 才看得见根因（落点表达式 ray pass=false）而不只盯着 goal 改。
    # ENG-P0-034（V4.1.2）：再加「effects 自走自亡」（读 game.json 原文的 effects）。
    if not errors:
        game_raw = None
        try:
            gp = gdir / "game.json"
            if gp.exists():
                game_raw = json.loads(gp.read_text(encoding="utf-8"))
        except Exception:
            game_raw = None
        errors.extend(place_moves_errors(eng))
        errors.extend(opening_no_action_errors(eng, state))
        errors.extend(opening_terminal_errors(eng, state))
        errors.extend(goal_lang_errors(eng, state))
        errors.extend(effects_selfkill_errors(game_raw))

    # ── 落点软警告：落子类棋子没写 place_targets（全盘空格都算落点）── 只警告不拦
    if not errors:
        try:
            warnings.extend(place_target_warnings(eng))
        except Exception:
            pass

    # ── 落点共线软警告：place 类开局合法落点全在一条线上（嵌套 map 遮蔽 it/idx 的典型症状）──
    if not errors:
        try:
            warnings.extend(opening_place_collinear_warnings(eng, state))
        except Exception:
            pass

    # ── 开局签名：每种棋子开局有多少合法走法（多种子聚合） ──
    # 这是「配置改了但引擎没生效」的照妖镜。随机设计下每个种子结果可能不同，
    # 取多次采样的最小值——某种子下为 0，说明存在「这种棋子完全动不了」的局面。
    # 同时按「阵营 + 兵种」记账：单看兵种合计会被另一方的同名棋子掩盖，
    # 出现过「红方整类棋子被抹掉定义、合计仍然不为 0」的漏检。
    opening, opening_runs, type_counts = {}, [], {}
    opening_side, runs_side, counts_side = {}, [], {}
    if not errors:
        try:
            for i in range(OPENING_SAMPLES):
                st_i = state if i == 0 else eng.new_state()
                id2type = {p.get("id"): p.get("type") for p in st_i.get("pieces", [])}
                id2side = {p.get("id"): p.get("side") for p in st_i.get("pieces", [])}
                if i == 0:
                    for p in st_i.get("pieces", []):
                        if p.get("is_alive", True):
                            t = p.get("type")
                            type_counts[t] = type_counts.get(t, 0) + 1
                            sd = p.get("side")
                            if sd:
                                d = counts_side.setdefault(sd, {})
                                d[t] = d.get(t, 0) + 1
                sides = sorted({p.get("side") for p in st_i.get("pieces", [])
                                if p.get("is_alive", True) and p.get("side")})
                run, run_side = {}, {}
                for side in sides:
                    for a in eng.legal_actions(st_i, side=side):
                        t = id2type.get(a.get("piece_id"))
                        if not t:
                            continue
                        run[t] = run.get(t, 0) + 1
                        sd = id2side.get(a.get("piece_id")) or side
                        d = run_side.setdefault(sd, {})
                        d[t] = d.get(t, 0) + 1
                opening_runs.append(run)
                runs_side.append(run_side)
            for t in type_counts:
                vals = [r.get(t, 0) for r in opening_runs]
                opening[t] = min(vals) if vals else 0
            for sd, tcnt in counts_side.items():
                for t in tcnt:
                    vals = [(r.get(sd) or {}).get(t, 0) for r in runs_side]
                    opening_side.setdefault(sd, {})[t] = min(vals) if vals else 0
            diffs = [t for t in opening if len({r.get(t, 0) for r in opening_runs}) > 1]
            if diffs:
                warnings.append(
                    f"开局签名在 {OPENING_SAMPLES} 个随机种子间抖动：{', '.join(diffs[:6])}"
                    "（随机布局/随机走法的正常表现，已取最小值统计）。")
        except Exception:
            errors.append("开局走法统计失败:\n" + traceback.format_exc(limit=4))
    stats["opening"] = opening
    stats["opening_runs"] = opening_runs
    stats["piece_counts"] = type_counts
    stats["opening_side"] = opening_side
    stats["piece_counts_side"] = counts_side

    # ── 可执行性探针（唯一的硬契约）──
    if not errors:
        sides0 = _actable(eng, state)
        if not sides0:
            errors.append("开局无任何可行动方（actable_sides 与 current_turn 都为空）")
        else:
            errors += _probe(eng, state, sides0, caps)

    # ── 稳定性：同一局面两次查询是否一致 ──
    # 不一致 = 活随机。允许运行（前端会重同步），只做提示，不驳回。
    if not errors:
        try:
            sides0 = _actable(eng, state)
            first = []
            for s in sides0:
                first += _norm(eng.legal_actions(state, side=s))
            again = []
            for s in sides0:
                again += _norm(eng.legal_actions(state, side=s))
            if first != again:
                unstable = len(set(first) ^ set(again))
                if caps["randomness"] == "live":
                    warnings.append(
                        f"活随机（已按 capabilities.randomness=live 声明放行）：同一局面两次查询"
                        f"有 {unstable} 个着法不同。前端会自动重同步，注意 apply_action 只做静态校验。")
                else:
                    warnings.append(
                        f"检测到活随机：同一局面两次查询有 {unstable} 个着法不同。本次放行。"
                        "若想让提示点完全稳定，改用 core.engine.state_rng(state, key) 取随机源"
                        "（种子随局面走，查询多少次都一样）；若确实需要每次重掷，"
                        "请在 manifest.json 声明 \"capabilities\": {\"randomness\": \"live\"}，"
                        "前端会开启重同步。")
        except Exception:
            errors.append("稳定性检查崩溃:\n" + traceback.format_exc(limit=4))

    # ── 随机对局（按可行动方驱动，支持异步 / 实时） ──
    applied, rejected, ai_used = 0, 0, 0
    tick_calls, tick_changes = 0, 0
    reject_detail = ""
    if not errors:
        try:
            span = 1.0 / max(0.2, caps["tick_hz"])
            sim_now = 0.0
            for ply in range(plies):
                if (state.get("game_status") or {}).get("state") == "ended":
                    break

                if caps["realtime"] and hasattr(eng, "tick"):
                    sim_now += span
                    tick_calls += 1
                    try:
                        try:
                            changed = bool(eng.tick(state, sim_now))
                        except TypeError:
                            changed = bool(eng.tick(state))
                        if changed:
                            tick_changes += 1
                    except Exception:
                        errors.append("tick() 崩溃:\n" + traceback.format_exc(limit=4))
                        break
                    if (state.get("game_status") or {}).get("state") == "ended":
                        break

                sides = _actable(eng, state)
                pool = []
                for s in sides:
                    for a in eng.legal_actions(state, side=s):
                        if isinstance(a, dict):
                            pool.append((s, a))
                if not pool:
                    # 「0 走法」本身可能是代走类设计；真正的坏改是「卡死」：
                    # 轮到的一方既没有可走的子，ai_action 也不代走，对局永远停在这。
                    if (state.get("game_status") or {}).get("state") == "ended":
                        break
                    sides_ai = []
                    for s in sides:
                        try:
                            cand = eng.ai_action(state, s) if hasattr(eng, "ai_action") else None
                        except Exception:
                            cand = None
                        if cand:
                            sides_ai.append((s, cand))
                    if not sides_ai:
                        msg = (
                            f"对局卡死：可行动方 {sides or '无'} 无任何合法动作，"
                            "ai_action 也不代走（该方棋子全部动不了）。若某类棋子设计为"
                            "「玩家不可操作」，必须让 ai_action 在轮到该方时代走。")
                        hint = stuck_hints(eng, state, sides)
                        errors.append(msg + ("\n" + hint if hint else ""))
                        break
                    s, a = random.choice(sides_ai)
                    a = dict(a)
                    a.setdefault("side", s)
                    try:
                        eng.apply_action(state, a)
                        ai_used += 1
                        applied += 1
                    except Exception as e:
                        errors.append(f"ai_action 给出的动作被 apply 拒绝（{e}）："
                                      f"{_where(state, a)}")
                        break
                    if applied <= 6 or applied % 5 == 0:
                        errors.extend(goal_lang_errors(eng, state))
                    if errors:
                        break
                    continue

                side, a = random.choice(pool)
                a = dict(a)
                a.setdefault("side", side)
                snapshot = copy.deepcopy(state)
                try:
                    eng.apply_action(state, a)
                    applied += 1
                    # goal 语义错误探针（ENG-P0-022）：evaluate_goals 会把 LangError
                    # 当作「条件不成立」吞掉（C1 实案：连五永远判不赢却零报错），
                    # 这里在走子后直接求值一次 goal，把被吞的 LangError 硬报出来。
                    if applied <= 6 or applied % 5 == 0:
                        errors.extend(goal_lang_errors(eng, state))
                    if errors:
                        break
                except Exception as e:
                    rejected += 1
                    # 回滚到动作前：apply 半途抛错可能已污染 state，不回滚会让
                    # 后续着法连坐全非法，把「一次违约」放大成「连续非法动作」。
                    state.clear()
                    state.update(snapshot)
                    if not reject_detail:
                        still = sure = False
                        try:
                            still = any(x.get("piece_id") == a.get("piece_id")
                                        and list(x.get("to") or []) == list(a.get("to") or [])
                                        for x in eng.legal_actions(state, side=side))
                            sure = True
                        except Exception:
                            pass
                        if not sure:
                            reject_detail = f"legal_actions 崩溃后无法复核：{_where(state, a)}（{e}）"
                        elif still:
                            reject_detail = (
                                f"{_where(state, a)} 在 legal_actions 里、apply_action 却拒绝（{e}）。"
                                "查询与执行判定不一致：apply 不得重掷随机、不得忽略动作里的 to、"
                                "不得先改 state 再校验。")
                        else:
                            reject_detail = (
                                f"legal_actions 返回了 apply_action 不认的动作：{_where(state, a)}（{e}）。"
                                "活随机下每次查询结果会变，apply 必须按静态规则接受任一「同一时刻"
                                "查到」的动作。")
                    if rejected > 3:
                        errors.append(f"连续非法动作（{rejected} 次，均已回滚）：{reject_detail}")
                        break
            if not errors and plies > 0:
                errors.extend(goal_lang_errors(eng, state))
            # AI 一步（若实现）
            if plies > 0 and not errors and (state.get("game_status") or {}).get("state") != "ended":
                sides = _actable(eng, state)
                side = sides[0] if sides else state.get("current_turn")
                ai = eng.ai_action(state, side) if hasattr(eng, "ai_action") else None
                if ai:
                    ai = dict(ai)
                    ai.setdefault("side", side)
                    eng.apply_action(state, ai)
                    ai_used = 1
        except Exception:
            errors.append("随机对局崩溃:\n" + traceback.format_exc(limit=6))

    stats.update({"applied": applied, "rejected": rejected, "ai_used": ai_used,
                  "history": len(state.get("move_history") or []),
                  "status": (state.get("game_status") or {}).get("state"),
                  "tick_calls": tick_calls, "tick_changes": tick_changes})
    if plies > 0 and applied == 0 and not errors and stats.get("initial_pieces", 0) > 0:
        warnings.append("随机对局未产生任何有效动作，请确认 legal_actions 是否为空")
    if plies > 0 and not errors:
        gs = state.get("game_status") or {}
        if gs.get("state") == "ended" and applied <= 1 and gs.get("winner"):
            # ENG-P0-026（QA-LIVE-007 C2/C2b）：原为 warning 被放行，两份坏交付
            # （合法点谓词恒空 + goal 里「双方都无合法点 + 子多者胜」→ 首手即终局）
            # 因此过了 validate。这里升为硬错误，且不再重复记 warning。
            errors.append(
                f"开局/首手就分出胜负（第 {max(applied, 1)} 手，"
                f"winner={gs.get('winner')!r}, win_condition={gs.get('win_condition')!r}）："
                "正常对局开局与首手后都应是 playing。开局后立刻判胜通常说明 goal.when "
                "过易或恒真。典型原因："
                "① goal.when 用「合法点/可行动作」谓词判终局，而该谓词恒返回空"
                "（两侧都「没有合法点」→ 判终局立刻成立），再配上子数/棋子数比较就首手判胜；"
                "②「判终局」的 def 写反了（开局就返回 true）；"
                "③ goal.when 本身恒真或条件过松。"
                "请核对 goal.when 与它引用的 defs，并先自查这些 def 在开局/首手的返回值："
                "用 eval_rule 工具直接求值，例如 "
                "{\"expr\": {\"<你的合法点 def 名>\": {\"s\": \"red\"}}} 看是否为空列表、"
                "{\"expr\": {\"len\": {\"<你的合法点 def 名>\": {\"s\": \"red\"}}}} 看数量是否 > 0，"
                "再逐个求值 goal.when 的子条件确认开局时全为 false。"
                "不要用「把落点放宽到全盘空格」之类改法绕过本错误——那只掩盖症状，规则仍然是错的。")

    if caps["realtime"] and tick_calls and not tick_changes:
        warnings.append(
            f"声明了实时（realtime.tick_hz={caps['tick_hz']:g}）但 {tick_calls} 次 tick 都没有"
            "推进状态：确认 tick(state, now) 真的实现了计时/冷却/自动移动，"
            "否则前端轮询只会空转。")

    print(json.dumps({"ok": not errors, "errors": errors[:8], "warnings": warnings[:8],
                      "stats": stats}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
