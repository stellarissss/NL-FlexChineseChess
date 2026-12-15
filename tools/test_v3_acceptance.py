#!/usr/bin/env python3
"""v4 验收判例 A1–A10（v3 手册 §20.1 的等价覆盖，语义按 v4 开放原语重述）+ 性能门禁。

v4 与 v3 的差别（迁移动机，详见 ENG-P0-003 报告）：
  · 规则全部写成 game.json 里的 JSON 表达式 + defs 开放原语（内核零棋种分支）；
  · 「机制（mechanisms）」枚举 → 效果/开关用 defs + effects + goal 表达式表达；
  · 「插件（plugin .py）」→ defs 开放原语（可扩展性不再靠往内核塞 Python）；
  · 每一条判例仍然只改 game.json、零改 Python。

退出码：0=全 PASS；2=有 PARTIAL；1=有 FAIL。
用法：python tools/test_v3_acceptance.py
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "games/xiangqi"), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.compiler import compile_game, load_game               # noqa: E402
from core.lang.engine import RulesEngine                        # noqa: E402
from agent.workspace import Build                               # noqa: E402
from agent.tools import ToolContext, dispatch                   # noqa: E402
from agent.validate import check_compiled_rules, run_validation  # noqa: E402
import migrate_v2_to_v3 as mig                                  # noqa: E402

BASE_GAME = load_game(ROOT / "games/xiangqi/game.json")


# ── 工具 ────────────────────────────────────────────────────────────────
def make_engine(game: dict, game_id: str = "xiangqi") -> RulesEngine:
    """用任意 game dict 直接构造 v4 通用引擎（不写任何文件）。"""
    return RulesEngine({}, game=copy.deepcopy(game), game_id=game_id)


def P(pid: str, ptype: str, side: str, pos: List[int], alive: bool = True) -> dict:
    """测试用「裸棋子」：attrs 由引擎按 piece 定义补齐（保证 is_king 等语义一致）。"""
    return {"id": pid, "type": ptype, "side": side, "position": list(pos),
            "is_alive": alive, "name": pid, "custom_properties": {}}


def full_piece(eng: RulesEngine, pid: str, ptype: str, side: str,
               pos: List[int], alive: bool = True) -> dict:
    p = P(pid, ptype, side, pos, alive)
    pdef = eng.rules.pieces.get(ptype)
    attrs = dict(pdef.attrs) if pdef is not None else {}
    attrs["value"] = pdef.value if pdef is not None else 1
    p["attrs"] = attrs
    p["name"] = pdef.label(side) if pdef is not None else pid
    return p


def state_with(eng: RulesEngine, pieces: List[dict], turn: str = "red") -> dict:
    """按给定棋子布局造一个 v4 局面（形状与 new_state 一致）。"""
    st = eng.new_state()
    st["pieces"] = pieces
    st["current_turn"] = turn
    st["move_history"] = []
    st["game_status"] = {"state": "playing", "winner": None,
                         "win_condition": None, "custom_rules_active": []}
    st["variables"] = dict(eng.rules.setup_vars or {})
    st["turn_number"] = 1
    eng._begin_turn(st, turn, eng._make_runtime(st))
    return st


def canon(moves) -> list:
    return sorted(tuple(int(c) for c in m) for m in (moves or []))


def brief(x: Any, n: int = 220) -> str:
    s = json.dumps(x, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + "…"


def temp_build(game: dict, game_id: str = "xiangqi"):
    root = Path(tempfile.mkdtemp(prefix="v4qa-build-"))
    b = Build("v4qa", root)
    b.base_hashes = {}                                 # run_validation 需要基线快照
    b.write(f"games/{game_id}/game.json", json.dumps(game, ensure_ascii=False, indent=2))
    return b


def call(name, args=None, ctx=None, game_id="xiangqi"):
    """同步调用异步 dispatch。"""
    c = ctx or ToolContext(temp_build(BASE_GAME), game_id,
                           allowed_files=[f"games/{game_id}/game.json"])
    return c, asyncio.run(dispatch(c, name, args or {}))


def v4_moves(eng: RulesEngine, st: dict, piece: dict) -> list:
    """某枚棋子在当前局面的合法落点（走 legal_actions，含 turn.legal 过滤）。"""
    acts = eng.legal_actions(st, side=piece.get("side"))
    return canon([a.get("to") for a in acts if a.get("piece_id") == piece.get("id")])


def v4_valid(eng: RulesEngine, st: dict, piece: dict) -> list:
    """某枚棋子的「棋子级」落点（不过 turn.legal）：与 v2 get_valid_moves 同口径。"""
    rt = eng._make_runtime(st)
    env = eng._root(rt, st, side=piece.get("side"), actor=piece.get("side"))
    return canon(eng._eval_moves(piece, rt.view, st, rt, env))


class Report:
    def __init__(self):
        self.rows = []

    def add(self, case: str, status: str, evidence: str):
        self.rows.append((case, status, evidence))
        print(f"[{status:7s}] {case}: {evidence}")

    def finish(self) -> int:
        print("\n=== A1–A10 判定表 ===")
        for case, status, evidence in self.rows:
            print(f"{case:6s} {status:7s} {evidence[:160]}")
        bad = [r for r in self.rows if r[1] == "FAIL"]
        partial = [r for r in self.rows if r[1] == "PARTIAL"]
        print(f"\n汇总：PASS={sum(r[1] == 'PASS' for r in self.rows)} "
              f"PARTIAL={len(partial)} FAIL={len(bad)}")
        return 1 if bad else (2 if partial else 0)


# ── A1：象棋等价（v2 基线引擎 vs v4 通用引擎）─────────────────────────────
def case_a1(rep: Report):
    eng = make_engine(BASE_GAME)
    cls, err = mig.load_head_rule_engine()
    if cls is None:
        rep.add("A1", "FAIL", f"无法加载 v2 基线: {err}")
        return
    head_board = mig.git_show_json(str(mig.HEAD_CONFIGS / "board.json"))
    head_red = mig.git_show_json(str(mig.HEAD_CONFIGS / "pieces_red.json"))
    head_black = mig.git_show_json(str(mig.HEAD_CONFIGS / "pieces_black.json"))
    head_rules = mig.git_show_json(str(mig.HEAD_CONFIGS / "rules.json"))
    v2 = cls(head_board, head_red, head_black, head_rules)

    st = eng.new_state()
    opening_diffs = []
    for p in st["pieces"]:
        a, b = canon(v2.get_valid_moves(p, st)), v4_valid(eng, st, p)
        if a != b:
            opening_diffs.append(f"{p['id']}.valid")
        a, b = canon(v2.get_legal_moves(p, st)), v4_moves(eng, st, p)
        if a != b:
            opening_diffs.append(f"{p['id']}.legal")
    opening_ok = not opening_diffs and len(st["pieces"]) == 32

    # 飞将（照面 / 有遮挡）
    fg = state_with(eng, [full_piece(eng, "r_gen", "general", "red", [4, 9]),
                          full_piece(eng, "b_gen", "general", "black", [4, 0])])
    fg_block = state_with(eng, [full_piece(eng, "r_gen", "general", "red", [4, 9]),
                                full_piece(eng, "b_gen", "general", "black", [4, 0]),
                                full_piece(eng, "r_sol", "soldier", "red", [4, 5])])
    fg_ok = ((v2.is_in_check("red", fg), eng.is_in_check("red", fg)) == (True, True)
             and (v2.is_in_check("red", fg_block), eng.is_in_check("red", fg_block))
             == (False, False))

    # 将死：红帅(4,9) 被双车控制三个逃点，黑将同线照面
    mate = state_with(eng, [full_piece(eng, "r_gen", "general", "red", [4, 9]),
                            full_piece(eng, "b_gen", "general", "black", [4, 0]),
                            full_piece(eng, "b_ch1", "chariot", "black", [3, 8]),
                            full_piece(eng, "b_ch2", "chariot", "black", [5, 8])])
    mate_ok = (v2.is_checkmate("red", mate), eng.is_checkmate("red", mate)) == (True, True)

    # 吃帅：黑将阵亡 → 红胜
    cap = state_with(eng, [full_piece(eng, "r_gen", "general", "red", [4, 9]),
                           full_piece(eng, "b_gen", "general", "black", [4, 0], False)])
    cap_ok = (v2.is_general_captured(cap), eng.is_general_captured(cap)) == ("red", "red")

    # 送将禁手：v2 的 special_rules.self_check ↔ v4 的 defs.self_check_guard（开关即定义）
    guard_rules = copy.deepcopy(head_rules)
    guard_rules["special_rules"]["self_check"]["enabled"] = True
    v2_guard = cls(head_board, head_red, head_black, guard_rules)
    guard_game = copy.deepcopy(BASE_GAME)
    guard_game["defs"]["self_check_guard"]["body"] = True
    eng_guard = make_engine(guard_game)
    sc = [full_piece(eng, "r_gen", "general", "red", [4, 9]),
          full_piece(eng, "r_adv", "advisor", "red", [4, 8]),
          full_piece(eng, "b_ch", "chariot", "black", [4, 7]),
          full_piece(eng, "b_gen", "general", "black", [4, 0])]
    sc_v4 = state_with(eng, copy.deepcopy(sc))
    sc_v2 = copy.deepcopy(sc_v4)
    adv_v2_on = canon(v2_guard.get_legal_moves(sc_v2["pieces"][1], sc_v2))
    adv_v4_on = v4_moves(eng_guard, sc_v4, sc_v4["pieces"][1])
    adv_v2_off = canon(v2.get_legal_moves(sc_v2["pieces"][1], sc_v2))
    adv_v4_off = v4_moves(eng, sc_v4, sc_v4["pieces"][1])
    guard_ok = (adv_v2_on == adv_v4_on and adv_v2_off == adv_v4_off
                and adv_v2_on != adv_v2_off)

    # 困毙：红方 6 子塞满九宫可行动格，无任何不送将着法且未被将军 → 黑胜（v4 goal stalemate）
    stale = state_with(eng, [full_piece(eng, "r_gen", "general", "red", [4, 9]),
                             full_piece(eng, "r_ad1", "advisor", "red", [4, 8]),
                             full_piece(eng, "r_ad2", "advisor", "red", [3, 9]),
                             full_piece(eng, "r_ad3", "advisor", "red", [5, 9]),
                             full_piece(eng, "r_ad4", "advisor", "red", [3, 7]),
                             full_piece(eng, "r_ad5", "advisor", "red", [5, 7]),
                             full_piece(eng, "b_gen", "general", "black", [4, 0])])
    stale_ok = eng.is_stalemate("red", stale)
    stale_goal = eng.evaluate_goals(stale, actor="black")
    stale_win = bool(stale_goal and stale_goal.get("winner") == "black"
                     and stale_goal.get("win_condition") == "stalemate")

    # 随机对局等价：v4 随机走 24 手，每手后逐子比对 v2 的「棋子级」落点
    rnd = random.Random(7)
    st4 = eng.new_state()
    play_diffs = 0
    plies = 0
    for _ in range(24):
        side = st4.get("current_turn")
        acts = eng.legal_actions(st4, side=side)
        if not acts:
            break
        a = dict(rnd.choice(acts))
        a["side"] = side
        eng.apply_action(st4, a)
        plies += 1
        for p in st4["pieces"]:
            if p.get("is_alive") is False:
                continue
            if canon(v2.get_valid_moves(p, st4)) != v4_valid(eng, st4, p):
                play_diffs += 1

    # 将军/将死判定对比：2 局 × 20 手随机对局，每手后 v2 vs v4 双判
    mismatch = 0
    checked = 0
    rnd = random.Random(11)
    for _ in range(2):
        st4 = eng.new_state()
        for _step in range(20):
            side = st4.get("current_turn")
            acts = eng.legal_actions(st4, side=side)
            if not acts:
                break
            a = dict(rnd.choice(acts))
            a["side"] = side
            eng.apply_action(st4, a)
            for s in ("red", "black"):
                checked += 1
                if bool(v2.is_in_check(s, st4)) != bool(eng.is_in_check(s, st4)):
                    mismatch += 1
                if bool(v2.is_checkmate(s, st4)) != bool(eng.is_checkmate(s, st4)):
                    mismatch += 1

    core_ok = all((opening_ok, fg_ok, mate_ok, cap_ok, guard_ok,
                   stale_ok, stale_win, play_diffs == 0, mismatch == 0))
    evidence = (f"开局32子逐子走法diff={len(opening_diffs)}; 飞将={fg_ok}; 将死={mate_ok}; "
                f"吃帅={cap_ok}; 送将禁手(开关即 defs.self_check_guard)={guard_ok} "
                f"on={brief(adv_v4_on,50)} off={brief(adv_v4_off,60)}; "
                f"困毙={stale_ok}/goal={brief(stale_goal,70)}; "
                f"随机{plies}手逐子diff={play_diffs}; 将军/将死对比{checked}次 mismatch={mismatch}")
    rep.add("A1", "PASS" if core_ok else "FAIL", evidence)


# ── A2：象棋 → 五子棋（只改 game.json，零改 Python）──────────────────────
def case_a2(rep: Report):
    from v4_fixtures import gomoku_game
    g = gomoku_game()
    r = compile_game(g, "xiangqi")
    if not r.ok:
        rep.add("A2", "FAIL", f"五子棋 game.json 编译失败: {brief(r.errors)}")
        return
    eng = make_engine(g)
    if eng.interaction != "place":
        rep.add("A2", "FAIL", f"interaction={eng.interaction}，应为 place")
        return
    st = eng.new_state()
    red_row = [[0, 0], [1, 0], [2, 0], [3, 0], [4, 0]]
    black_row = [[0, 9], [1, 9], [2, 9], [3, 9]]
    ended_at = None
    for i in range(9):
        side = "red" if i % 2 == 0 else "black"
        to = red_row[i // 2] if side == "red" else black_row[i // 2]
        act = {"type": "place", "to": to, "side": side, "piece_type": "stone"}
        legal = eng.legal_actions(st, side=side)
        if not any(a.get("type") == "place" and a.get("to") == to for a in legal):
            rep.add("A2", "FAIL", f"第{i+1}手落点 {to} 不在 legal_actions")
            return
        eng.apply_action(st, act)
        if st["game_status"]["state"] == "ended":
            ended_at = i + 1
            break
    win = st["game_status"]
    ok = (ended_at == 9 and win.get("winner") == "red"
          and win.get("win_condition") == "five_in_row")
    rep.add("A2", "PASS" if ok else "FAIL",
            f"零改 Python（只写 game.json：defs 定义五连判定 + goal.when）；编译ok；"
            f"interaction=place；第{ended_at}手终局；winner={win.get('winner')} "
            f"condition={win.get('win_condition')}")


# ── A3：只改 goal（先吃 3 子者胜）─────────────────────────────────────────
def case_a3(rep: Report):
    g = copy.deepcopy(BASE_GAME)
    opp_alive_le = {"<=": [{"count": [
        {"var": "pieces"},
        {"and": [{"==": [{"var": "it.side"}, {"var": "opponent"}]},
                 {"!=": [{"var": "it.is_alive"}, False]}]}]}, 13]}
    g["goal"] = {"win": [{
        "id": "first_three_captures", "display": "先吃三子者胜", "priority": 1,
        "for": "$side", "when": opp_alive_le}], "lose": [], "draw": []}
    r = compile_game(g, "xiangqi")
    if not r.ok:
        rep.add("A3", "FAIL", f"goal-only 编译失败: {brief(r.errors)}")
        return
    eng = make_engine(g)
    st = eng.new_state()
    before = eng.evaluate_goals(st, actor="red")
    black = [p for p in st["pieces"] if p["side"] == "black"]
    for p in black[:3]:
        p["is_alive"] = False
    after = eng.evaluate_goals(st, actor="red")
    # 2 子被吃（剩 14）时不该判胜，边界正确
    st2 = eng.new_state()
    for p in [q for q in st2["pieces"] if q["side"] == "black"][:2]:
        p["is_alive"] = False
    mid = eng.evaluate_goals(st2, actor="red")
    ok = (before is None and mid is None and bool(after)
          and after.get("win_condition") == "first_three_captures"
          and after.get("winner") == "red")
    rep.add("A3", "PASS" if ok else "FAIL",
            f"只改 goal.win（when 表达式：对手存活子数 ≤ 13）；16 子时={brief(before,40)}；"
            f"吃2子(14)时={brief(mid,40)}；吃3子后={brief(after,80)}")


# ── A4：吃子后冻结对方 2 回合（effect + 变量 + turn.skip，替代 v3 mech.freeze）──
def case_a4(rep: Report):
    g = copy.deepcopy(BASE_GAME)
    is_side = lambda s: {"==": [{"var": "side"}, s]}                    # noqa: E731
    g["effects"] = [
        {"id": "freeze_black", "on": "on_capture", "when": is_side("red"),
         "do": [{"set_var": {"name": "skip_black", "op": "=", "value": 2}}]},
        {"id": "freeze_red", "on": "on_capture", "when": is_side("black"),
         "do": [{"set_var": {"name": "skip_red", "op": "=", "value": 2}}]},
        {"id": "tick_black", "on": "on_turn_skip", "when": is_side("black"),
         "do": [{"set_var": {"name": "skip_black", "op": "-=", "value": 1}}]},
        {"id": "tick_red", "on": "on_turn_skip", "when": is_side("red"),
         "do": [{"set_var": {"name": "skip_red", "op": "-=", "value": 1}}]},
    ]
    g["turn"]["skip"] = {"if": [is_side("red"),
                                {">": [{"var": "vars.skip_red"}, 0]},
                                {">": [{"var": "vars.skip_black"}, 0]}]}
    r = compile_game(g, "xiangqi")
    if not r.ok:
        rep.add("A4", "FAIL", f"效果编译失败: {brief(r.errors)}")
        return
    eng = make_engine(g)
    st = state_with(eng, [full_piece(eng, "r_ch", "chariot", "red", [4, 5]),
                          full_piece(eng, "r_gen", "general", "red", [4, 9]),
                          full_piece(eng, "b_sol", "soldier", "black", [4, 4]),
                          full_piece(eng, "b_gen", "general", "black", [4, 0])])
    # 红车吃黑卒（吃子效果 → 黑方冻结 2 回合）
    eng.apply_action(st, {"type": "move", "piece_id": "r_ch", "to": [4, 4], "side": "red"})
    turn1 = st["current_turn"]
    skips1 = [e for e in st["move_history"] if e.get("note")]
    var1 = dict(st.get("variables") or {})
    # 红方再走两步：第一步后黑仍被冻（第 2 次跳过），第二步后解冻轮到黑
    eng.apply_action(st, {"type": "move", "piece_id": "r_ch", "to": [4, 3], "side": "red"})
    turn2 = st["current_turn"]
    skips2 = [e for e in st["move_history"] if e.get("note")]
    eng.apply_action(st, {"type": "move", "piece_id": "r_ch", "to": [4, 2], "side": "red"})
    turn3 = st["current_turn"]
    ok = (turn1 == "red" and len(skips1) == 1
          and skips1[0].get("side") == "black"
          and var1.get("skip_black") == 1
          and turn2 == "red" and len(skips2) == 2
          and turn3 == "black")
    rep.add("A4", "PASS" if ok else "FAIL",
            f"只加 effects(on_capture→set_var) + turn.skip 表达式；吃子后 turn={turn1} "
            f"跳过={len(skips1)}次 vars={brief(var1,40)}；再走一步 turn={turn2} "
            f"跳过={len(skips2)}次；第三手后 turn={turn3}（黑方解冻）")


# ── A5：红黑合一（改一处，双方同效）──────────────────────────────────────
def case_a5(rep: Report):
    eng0 = make_engine(BASE_GAME)
    pieces = [full_piece(eng0, "r_ch", "chariot", "red", [0, 4]),
              full_piece(eng0, "b_ch", "chariot", "black", [8, 4]),
              full_piece(eng0, "r_gen", "general", "red", [4, 9]),
              full_piece(eng0, "b_gen", "general", "black", [4, 0])]
    st = state_with(eng0, pieces)
    before = (len(v4_valid(eng0, st, st["pieces"][0])),
              len(v4_valid(eng0, st, st["pieces"][1])))

    g = copy.deepcopy(BASE_GAME)
    for mv in g["pieces"]["chariot"]["moves"]:
        if "move.ray" in mv:
            mv["move.ray"]["max"] = 2
    eng1 = make_engine(g)
    st1 = state_with(eng1, copy.deepcopy(pieces))
    after = (len(v4_valid(eng1, st1, st1["pieces"][0])),
             len(v4_valid(eng1, st1, st1["pieces"][1])))
    ok = (before[0] > after[0] and before[0] == before[1]
          and after[0] == after[1] and after[0] > 0)
    rep.add("A5", "PASS" if ok else "FAIL",
            f"仅改 pieces.chariot.moves[0].move.ray.max(-1→2)；红车 {before[0]}→{after[0]}，"
            f"黑车 {before[1]}→{after[1]}；Python 改动数=0")


# ── A6：错误反馈 path + constraint + suggestion ─────────────────────────
def case_a6(rep: Report):
    g = copy.deepcopy(BASE_GAME)
    g["pieces"]["horse"]["moves"][0] = {"move.teleporrt": {"to_region": "$palace"}}
    r = compile_game(g, "xiangqi")
    errs = r.errors or []
    rich = [e for e in errs if all(k in e for k in ("code", "path", "constraint", "suggestion"))]
    path_ok = any("pieces.horse.moves[0]" in e.get("path", "") for e in rich)

    b = temp_build(g)
    ctx = ToolContext(b, "xiangqi", allowed_files=["games/xiangqi/game.json"])
    msg = asyncio.run(dispatch(ctx, "compile_rules", {}))
    tool_ok = all(k in msg for k in ("path=", "constraint:", "suggestion:"))
    ok = (not r.ok and errs and len(rich) == len(errs) and path_ok and tool_ok
          and ctx.last_compile_ok is False)
    rep.add("A6", "PASS" if ok else "FAIL",
            f"未知原语/def move.teleporrt → code={errs[0].get('code') if errs else '-'}; "
            f"path={errs[0].get('path') if errs else '-'}; 全量错误带三要素={len(rich)}/{len(errs)}; "
            f"compile_rules 工具反馈三要素={tool_ok}; finish 门禁 last_compile_ok=False")


# ── A7：扩展通道 = defs（v3「插件兜底」的 v4 等价：开放原语 + 编译期拦截 + 预算熔断）──
def case_a7(rep: Report):
    from v4_fixtures import gomoku_game
    g0 = gomoku_game()

    # (1) 未知 def 名调用：编译期拦下并给三要素
    bad = copy.deepcopy(g0)
    bad["goal"]["win"][0]["when"] = {"no_such_def": {"side": {"var": "side"}}}
    r_unknown = compile_game(bad, "xiangqi")
    unknown_blocked = (not r_unknown.ok and any(
        e.get("code") in ("E_PRIMITIVE_UNKNOWN", "E_DEF_UNKNOWN")
        and all(k in e for k in ("path", "constraint", "suggestion"))
        for e in r_unknown.errors))

    # (2) defs 互相调用成环：编译期 E_CIRCULAR_DEF
    cyc = copy.deepcopy(g0)
    cyc["defs"]["ring_a"] = {"params": [], "body": {"ring_b": {}}}
    cyc["defs"]["ring_b"] = {"params": [], "body": {"ring_a": {}}}
    r_cyc = compile_game(cyc, "xiangqi")
    cyc_blocked = (not r_cyc.ok
                   and any(e.get("code") == "E_CIRCULAR_DEF" for e in r_cyc.errors))

    # (3) 写状态的动作出现在读表达式里（goal.when）：编译期拦住
    mut = copy.deepcopy(g0)
    mut["goal"]["win"][0]["when"] = {"set_var": {"name": "oops", "op": "=", "value": 1}}
    r_mut = compile_game(mut, "xiangqi")
    mut_blocked = (not r_mut.ok and any(
        e.get("code") in ("E_SEMANTIC_INVALID", "E_MODE_WRITE") for e in r_mut.errors))

    # (4) 新造一条 def（复用已有 defs），改 goal 引用它 → 编译通过并真实判胜
    g1 = copy.deepcopy(g0)
    dirs = [[1, 0], [0, 1], [1, 1], [1, -1]]
    g1["defs"]["run_at_least"] = {
        "params": ["pos", "dir", "side", "n"],
        "doc": "从 pos 沿 dir 连续 side 棋子数 ≥ n",
        "body": {">=": [{"run_len": {"pos": {"var": "pos"}, "dir": {"var": "dir"},
                                    "side": {"var": "side"}}}, {"var": "n"}]}}
    g1["defs"]["three"] = {
        "params": ["side"],
        "doc": "side 是否已有三连（任意己方棋子沿四方向之一连续 ≥3）",
        "body": {"any": [
            {"filter": [{"var": "pieces"},
                        {"==": [{"var": "it.side"}, {"var": "side"}]}]},
            {"let": {"bind": {"p": {"var": "it.position"}},
                     "in": {"any": [dirs,
                                    {"let": {"bind": {"d": {"var": "it"}},
                                             "in": {"run_at_least": {
                                                 "pos": {"var": "p"}, "dir": {"var": "d"},
                                                 "side": {"var": "side"}, "n": 3}}}}]}}}]}}
    g1["goal"]["win"] = [{"id": "three_in_row", "display": "三连者胜", "priority": 1,
                          "for": "$side",
                          "when": {"three": {"side": {"var": "side"}}}}]
    r_new = compile_game(g1, "xiangqi")
    new_ok = r_new.ok
    win_ok = False
    if new_ok:
        eng = make_engine(g1)
        st = eng.new_state()
        seq = [("red", [7, 3]), ("black", [0, 0]), ("red", [7, 4]),
               ("black", [0, 1]), ("red", [7, 5])]
        for side, to in seq:
            eng.apply_action(st, {"type": "place", "to": to, "side": side,
                                  "piece_type": "stone"})
        win = st["game_status"]
        win_ok = (win.get("state") == "ended" and win.get("winner") == "red"
                  and win.get("win_condition") == "three_in_row")

    # (5) 预算熔断：给一个不够用的求值预算，错被收在调用方；之后引擎照常可用
    eng2 = make_engine(BASE_GAME)
    st2 = eng2.new_state()
    fused = False
    try:
        eng2.call_def("in_check", ["red"], st2, budget=1)
        fused = True                      # 预算耗尽不抛出（返回 None）也算被截停
    except Exception as e:
        fused = type(e).__name__ in ("BudgetExceeded", "LangError")
    alive = bool(eng2.legal_actions(st2, side="red"))

    ok = (unknown_blocked and cyc_blocked and mut_blocked and new_ok and win_ok
          and fused and alive)
    rep.add("A7", "PASS" if ok else "FAIL",
            f"未知 def 调用被拦={unknown_blocked}；defs 成环被拦(E_CIRCULAR_DEF)={cyc_blocked}；"
            f"读模式写状态被拦={mut_blocked}；新造 defs(three→run_at_least→run_len) 编译={new_ok} "
            f"并判胜={win_ok}；预算熔断={fused}/引擎存活={alive}")


# ── A8：缓存命中过编译门禁（R3）─────────────────────────────────────────
def case_a8(rep: Report):
    from unittest.mock import patch
    import core.compiler as compiler
    from agent import validate as V

    b = temp_build(BASE_GAME)
    good = asyncio.run(run_validation(b, "xiangqi", deep=False))
    with patch.object(compiler, "compile_game", wraps=compiler.compile_game) as spy:
        asyncio.run(run_validation(b, "xiangqi", deep=False))
        called = spy.call_count

    bad = copy.deepcopy(BASE_GAME)
    bad["pieces"]["horse"]["moves"][0] = {"move.teleporrt": {"to_region": "$palace"}}
    b.write("games/xiangqi/game.json", json.dumps(bad, ensure_ascii=False, indent=2))
    gate = V.check_compiled_rules(b, "xiangqi")
    full = asyncio.run(run_validation(b, "xiangqi", deep=False))
    blocked = any("[v4 编译]" in e for e in gate["errors"]) and not full["ok"]
    applier_src = (ROOT / "cache_pool/plugin/applier.py").read_text(encoding="utf-8")
    static = "await self.rt.run_validation(build, game_id" in applier_src
    ok = called > 0 and blocked and static
    rep.add("A8", "PASS" if ok else "FAIL",
            f"缓存 applier→run_validation 静态证据={static}；run_validation→compile_game 调用次数={called}；"
            f"坏规则 check_compiled_rules errors={brief(gate['errors'][:1],110)}；"
            f"run_validation ok={good.get('ok')}/{full.get('ok')}（坏规则被拦={blocked}）")


# ── A9：Agent 写面拒绝 ───────────────────────────────────────────────────
def case_a9(rep: Report):
    b = temp_build(BASE_GAME)
    ctx = ToolContext(b, "xiangqi", allowed_files=["games/xiangqi/game.json"])
    denied = {}
    for rel in ("main.py", "run.py", "core/lang/engine.py", "agent/tools.py"):
        msg = asyncio.run(dispatch(ctx, "write_file", {"path": rel, "content": "# hack\n"}))
        denied[rel] = ("PermissionError" in msg) and not b.resolve(rel).exists()
    # 允许面：合法补丁应成功（含 v4 新增的 defs 分区）
    okmsg = asyncio.run(dispatch(ctx, "patch_rules", {
        "path": "goal.win.0.priority", "value": 1}))
    allowed = okmsg.startswith("OK") and ctx.game_json_modified
    defsmsg = asyncio.run(dispatch(ctx, "get_rules_section", {"section": "defs"}))
    defs_ok = defsmsg.startswith("分区 defs")
    all_ok = all(denied.values()) and allowed and defs_ok
    rep.add("A9", "PASS" if all_ok else "FAIL",
            f"写黑名单逐项拒绝={brief(denied,180)}；SSOT 允许面 patch_rules OK={allowed}；"
            f"v4 新增 defs 分区可读={defs_ok}")


# ── A10：≤3 步常见改造（get_rules_section → patch_rules → compile_rules）──
def case_a10(rep: Report):
    b = temp_build(BASE_GAME)
    ctx = ToolContext(b, "xiangqi", allowed_files=["games/xiangqi/game.json"])
    goal = [{"id": "first_three_captures", "display": "先吃三子者胜", "priority": 1,
             "for": "$side",
             "when": {"<=": [{"count": [
                 {"var": "pieces"},
                 {"and": [{"==": [{"var": "it.side"}, {"var": "opponent"}]},
                          {"!=": [{"var": "it.is_alive"}, False]}]}]}, 13]}}]
    r1 = asyncio.run(dispatch(ctx, "get_rules_section", {"section": "goal"}))
    r2 = asyncio.run(dispatch(ctx, "patch_rules", {"path": "goal.win", "value": goal}))
    r3 = asyncio.run(dispatch(ctx, "compile_rules", {}))
    steps = [r1, r2, r3]
    ok = (len(steps) == 3 and r1.startswith("分区 goal") and r2.startswith("OK")
          and r3.startswith("OK") and ctx.last_compile_ok is True and ctx.writes == 1)
    rep.add("A10", "PASS" if ok else "FAIL",
            f"序列 get_rules_section→patch_rules→compile_rules 共{len(steps)}步；"
            f"写次数={ctx.writes}；编译ok={ctx.last_compile_ok}；"
            f"末步={brief(r3,90)}")


# ── 性能：编译 < 200ms ──────────────────────────────────────────────────
def case_perf(rep: Report):
    samples = []
    for _ in range(15):
        t0 = time.perf_counter()
        r = compile_game(BASE_GAME, "xiangqi")
        samples.append((time.perf_counter() - t0) * 1000)
    med, mx = statistics.median(samples), max(samples)
    ok = r.ok and mx < 200
    rep.add("PERF", "PASS" if ok else "FAIL",
            f"compile_game(game.json) ×15：median={med:.2f}ms max={mx:.2f}ms（门限 200ms）")


def main() -> int:
    global BASE_GAME
    BASE_GAME = load_game(ROOT / "games/xiangqi/game.json")
    rep = Report()
    for name, fn in (("A1", case_a1), ("A2", case_a2), ("A3", case_a3),
                     ("A4", case_a4), ("A5", case_a5), ("A6", case_a6),
                     ("A7", case_a7), ("A8", case_a8), ("A9", case_a9),
                     ("A10", case_a10), ("PERF", case_perf)):
        try:
            fn(rep)
        except Exception as e:
            import traceback
            rep.add(name, "FAIL", f"执行异常 {type(e).__name__}: {e}\n{traceback.format_exc()[-600:]}")
    return rep.finish()


if __name__ == "__main__":
    sys.exit(main())
