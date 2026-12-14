#!/usr/bin/env python3
"""v3 验收判例 A1–A10（手册 §20.1）+ 性能门禁。

每条判例真实执行并打印 PASS / FAIL / PARTIAL + 断言证据。
退出码：0=全 PASS；2=有 PARTIAL；1=有 FAIL。
用法：python tools/test_v3_acceptance.py
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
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
from agent.workspace import Build                               # noqa: E402
from agent.tools import ToolContext, dispatch                   # noqa: E402
from agent.validate import check_compiled_rules, run_validation  # noqa: E402
import migrate_v2_to_v3 as mig                                  # noqa: E402

BASE_GAME = load_game(ROOT / "games/xiangqi/game.json")
_ENGINE_MOD = None


# ── 工具 ────────────────────────────────────────────────────────────────
def engine_module():
    global _ENGINE_MOD
    if _ENGINE_MOD is None:
        path = ROOT / "games/xiangqi/engine.py"
        spec = importlib.util.spec_from_file_location("v3_qa_engine_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _ENGINE_MOD = mod
    return _ENGINE_MOD


def make_engine(game: dict):
    """用临时 game dict 构造 Engine：只补丁 load_game，不写任何文件。"""
    mod = engine_module()
    orig = mod.load_game
    mod.load_game = lambda _path, _g=copy.deepcopy(game): copy.deepcopy(_g)
    try:
        return mod.Engine({})
    finally:
        mod.load_game = orig


def vm_for(game: dict):
    from v3 import PrimitiveVM                                  # noqa: E402
    r = compile_game(game, "xiangqi")
    assert r.ok, f"game 编译失败: {r.errors}"
    return PrimitiveVM(r.compiled)


def P(pid: str, ptype: str, side: str, pos: List[int], alive: bool = True) -> dict:
    return {"id": pid, "type": ptype, "side": side, "position": list(pos),
            "is_alive": alive, "name": pid, "custom_properties": {}}


def state_of(pieces: List[dict], turn: str = "red") -> dict:
    return {
        "board": {"width": 9, "height": 10},
        "pieces": pieces,
        "current_turn": turn,
        "move_history": [],
        "game_status": {"state": "playing", "winner": None,
                        "win_condition": None, "custom_rules_active": []},
        "mechanisms": {"skip_turns": [], "ai_control": [], "random_moves": [],
                       "extra_turns": [], "move_limits": [], "player_control": []},
    }


def canon(moves) -> list:
    return sorted(tuple(m) for m in (moves or []))


def brief(x: Any, n: int = 220) -> str:
    s = json.dumps(x, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + "…"


def temp_build(game: dict, game_id: str = "xiangqi"):
    root = Path(tempfile.mkdtemp(prefix="v3qa-build-"))
    b = Build("v3qa", root)
    b.base_hashes = {}                                 # run_validation 需要基线快照
    b.write(f"games/{game_id}/game.json", json.dumps(game, ensure_ascii=False, indent=2))
    return b


def call(name, args=None, ctx=None, game_id="xiangqi"):
    """同步调用异步 dispatch。"""
    c = ctx or ToolContext(temp_build(BASE_GAME), game_id,
                           allowed_files=[f"games/{game_id}/game.json"])
    return c, asyncio.run(dispatch(c, name, args or {}))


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


# ── A1：象棋等价（含 R1 困毙差异）────────────────────────────────────────
def case_a1(rep: Report):
    vm = vm_for(BASE_GAME)
    cls, err = mig.load_head_rule_engine()
    if cls is None:
        rep.add("A1", "FAIL", f"无法加载 v2 基线: {err}")
        return
    head_board = mig.git_show_json(str(mig.HEAD_CONFIGS / "board.json"))
    head_red = mig.git_show_json(str(mig.HEAD_CONFIGS / "pieces_red.json"))
    head_black = mig.git_show_json(str(mig.HEAD_CONFIGS / "pieces_black.json"))
    head_rules = mig.git_show_json(str(mig.HEAD_CONFIGS / "rules.json"))
    v2 = cls(head_board, head_red, head_black, head_rules)

    st = vm.new_state_from_setup()
    diffs = []
    for p in st["pieces"]:
        for meth in ("get_valid_moves", "get_legal_moves"):
            a, b = canon(getattr(v2, meth)(p, st)), canon(getattr(vm, meth)(p, st))
            if a != b:
                diffs.append(f"{p['id']}.{meth}")
    opening_ok = not diffs and len(st["pieces"]) == 32

    # 飞将（照面 / 有遮挡）
    fg = state_of([P("r_gen", "general", "red", [4, 9]),
                   P("b_gen", "general", "black", [4, 0])])
    fg_block = copy.deepcopy(fg)
    fg_block["pieces"].append(P("r_sol", "soldier", "red", [4, 5]))
    fg_ok = ((v2.is_in_check("red", fg), vm.is_in_check("red", fg)) == (True, True)
             and (v2.is_in_check("red", fg_block), vm.is_in_check("red", fg_block)) == (False, False))

    # 将死：红帅(4,9) 被双车控制三个逃点，黑将同线照面
    mate = state_of([P("r_gen", "general", "red", [4, 9]),
                     P("b_gen", "general", "black", [4, 0]),
                     P("b_ch1", "chariot", "black", [3, 8]),
                     P("b_ch2", "chariot", "black", [5, 8])])
    mate_ok = (v2.is_checkmate("red", mate), vm.is_checkmate("red", mate)) == (True, True)

    # 吃帅：黑将阵亡 → 红胜
    cap = state_of([P("r_gen", "general", "red", [4, 9]),
                    P("b_gen", "general", "black", [4, 0], False)])
    cap_ok = (v2.is_general_captured(cap), vm.is_general_captured(cap)) == ("red", "red")

    # 送将禁手：开/关两种机制下 v2 与 v3 均一致
    guard_rules = copy.deepcopy(head_rules)
    guard_rules["special_rules"]["self_check"]["enabled"] = True
    v2_guard = cls(head_board, head_red, head_black, guard_rules)
    guard_game = copy.deepcopy(BASE_GAME)
    for m in guard_game["mechanisms"]:
        if m.get("id") == "self_check_guard":
            m["enabled"] = True
    vm_guard = vm_for(guard_game)
    selfcheck = state_of([P("r_gen", "general", "red", [4, 9]),
                          P("r_adv", "advisor", "red", [4, 8]),
                          P("b_ch", "chariot", "black", [4, 7]),
                          P("b_gen", "general", "black", [4, 0])])
    adv_v2_on = canon(v2_guard.get_legal_moves(selfcheck["pieces"][1], selfcheck))
    adv_v3_on = canon(vm_guard.get_legal_moves(selfcheck["pieces"][1], selfcheck))
    adv_v2_off = canon(v2.get_legal_moves(selfcheck["pieces"][1], selfcheck))
    adv_v3_off = canon(vm.get_legal_moves(selfcheck["pieces"][1], selfcheck))
    guard_ok = (adv_v2_on == adv_v3_on and adv_v2_off == adv_v3_off
                and adv_v2_on != adv_v2_off)

    # R1：困毙 —— 红方 7 子塞满九宫可行动格，无任何不送将着法且未被将军
    stale = state_of([P("r_gen", "general", "red", [4, 9]),
                      P("r_ad1", "advisor", "red", [4, 8]),
                      P("r_ad2", "advisor", "red", [3, 9]),
                      P("r_ad3", "advisor", "red", [5, 9]),
                      P("r_ad4", "advisor", "red", [3, 7]),
                      P("r_ad5", "advisor", "red", [5, 7]),
                      P("b_gen", "general", "black", [4, 0])])
    v3_stale = vm.is_stalemate("red", stale)
    v3_goal = vm.goals.evaluate(stale, "black")   # 轮红无着 → 引擎按上一步行动方求胜负
    v2_engine_src = mig.git_show("games/xiangqi/engine.py") or ""
    r1_divergence = bool(v3_stale and "stalemate" not in v2_engine_src)

    core_ok = all((opening_ok, fg_ok, mate_ok, cap_ok, guard_ok))
    evidence = (f"开局32子逐子走法diff={len(diffs)}; 飞将={fg_ok}; 将死={mate_ok}; "
                f"吃帅={cap_ok}; 送将禁手(开/关)={guard_ok} "
                f"on={brief(adv_v2_on,80)} off={brief(adv_v2_off,80)}; "
                f"R1 困毙 v3={v3_stale}/goal={brief(v3_goal,90)}, v2引擎无stalemate={r1_divergence}")
    if core_ok and r1_divergence:
        rep.add("A1", "PARTIAL", evidence + "；困毙差异非实现缺陷但 A1『逐项一致』未满足")
    elif core_ok:
        rep.add("A1", "PASS", evidence)
    else:
        rep.add("A1", "FAIL", evidence + f"; core_checks={opening_ok,fg_ok,mate_ok,cap_ok,guard_ok}")


# ── A2：象棋 → 五子棋（只改 game.json）──────────────────────────────────
def case_a2(rep: Report):
    g = copy.deepcopy(BASE_GAME)
    g["setup"]["pieces"] = []                         # 空盘（布局变更由 game.json 声明）
    g["pieces"]["soldier"]["moves"].append({"move.place_empty": {}})
    g["goal"] = {
        "win": [{"id": "five_in_row", "display": "五子连珠", "priority": 1,
                 "for": "$side",
                 "achieve": {"pattern": "consecutive", "length": 5,
                             "directions": ["h", "v", "diag1", "diag2"],
                             "of_side": "$side"}}],
        "lose": [], "draw": [],
    }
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
        act = {"type": "place", "to": to, "side": side, "piece_type": "soldier"}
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
            f"零改 Python；编译ok；interaction=place；第{ended_at}手终局；"
            f"winner={win.get('winner')} condition={win.get('win_condition')}")


# ── A3：先吃 3 子者胜（只用 goal 声明）──────────────────────────────────
def case_a3(rep: Report):
    g = copy.deepcopy(BASE_GAME)
    g["goal"] = {"win": [{
        "id": "first_three_captures",
        "priority": 1, "for": "$side",
        "achieve": {"pattern": "condition", "cond": {"cond.all": {"conditions": []}}},
        "test": {"cond.count": {
            "select": {"select": "pieces", "of_side": "$opponent",
                       "where": [{"cond.is_alive": {}}]},
            "op": "<=", "value": 13,
        }},
    }], "lose": [], "draw": []}
    r = compile_game(g, "xiangqi")
    if not r.ok:
        rep.add("A3", "FAIL", f"goal-only 编译失败: {brief(r.errors)}")
        return
    vm = vm_for(g)
    st = vm.new_state_from_setup()
    alive_black = [p for p in st["pieces"] if p["side"] == "black"]
    before = vm.goals.evaluate(st, "red")
    for p in alive_black[:3]:
        p["is_alive"] = False
    after = vm.goals.evaluate(st, "red")
    from v3 import Context                                    # noqa: E402
    raw_ctx = Context(vm, vm.new_state_from_setup(), side="red", actor="red")
    raw = raw_ctx.eval_condition({"cond.count": {
        "select": {"select": "pieces", "of_side": "$opponent"},
        "op": "<=", "value": 13}})
    # 独立缺陷探针：把 cond.count 直接写进 achieve 时，GoalEvaluator 把 list 传给
    # eval_condition（应传 eval_conditions）→ 无条件判胜。记录为遗留 Bug，不改 A3 判定。
    bug_game = copy.deepcopy(BASE_GAME)
    bug_game["goal"] = {"win": [{
        "id": "bug_probe", "priority": 1, "for": "$side",
        "achieve": {"pattern": "condition", "cond": {"cond.count": {
            "select": {"select": "pieces", "of_side": "$opponent"},
            "op": "<=", "value": 13}}},
    }], "lose": [], "draw": []}
    bug_vm = vm_for(bug_game)
    bug_hit = bool(bug_vm.goals.evaluate(bug_vm.new_state_from_setup(), "red"))

    ok = before is None and bool(after) and after.get("win_condition") == "first_three_captures" \
        and after.get("winner") == "red" and after.get("pattern") == "condition"
    rep.add("A3", "PASS" if ok else "FAIL",
            f"仅改 goal（achieve.condition + test.cond.count 存活对方子≤13）；"
            f"16子时={brief(before,80)}；吃3子后={brief(after,90)}；"
            f"直接 cond.count 求值={raw}；遗留缺陷：cond 直写 achieve 开局误判胜={bug_hit}")


# ── A4：吃子后冻结对方 2 回合（mechanisms/effects）──────────────────────
def case_a4(rep: Report):
    g = copy.deepcopy(BASE_GAME)
    g["effects"] = [{"id": "freeze_on_capture", "on": "effect.on_capture",
                     "do": [{"action.apply_mech": {"mech": "mech.freeze",
                                                   "side": "$opponent", "turns": 2}}]}]
    r = compile_game(g, "xiangqi")
    if not r.ok:
        rep.add("A4", "FAIL", f"效果编译失败: {brief(r.errors)}")
        return
    eng = make_engine(g)
    st = eng.new_state()
    st["pieces"] = [P("r_ch", "chariot", "red", [4, 5]),
                    P("r_gen", "general", "red", [4, 9]),
                    P("b_sol", "soldier", "black", [4, 4]),
                    P("b_gen", "general", "black", [4, 0])]
    eng.apply_action(st, {"type": "move", "piece_id": "r_ch", "to": [4, 4], "side": "red"})
    skip1 = copy.deepcopy(st.get("mechanisms", {}).get("skip_turns") or [])
    turn1 = st["current_turn"]
    eng.apply_action(st, {"type": "move", "piece_id": "r_gen", "to": [3, 9], "side": "red"})
    skip2 = list(st.get("mechanisms", {}).get("skip_turns") or [])
    turn2 = st["current_turn"]
    ok = (turn1 == "red" and turn2 == "red" and len(skip1) == 1
          and skip1[0].get("side") == "black" and skip1[0].get("remaining") == 1
          and not skip2)
    rep.add("A4", "PASS" if ok else "FAIL",
            f"仅声明 effect.on_capture→action.apply_mech(mech.freeze,turns=2)；"
            f"首吃后 turn={turn1} skip={brief(skip1,100)}；"
            f"次走后 turn={turn2} skip={brief(skip2,60)}")


# ── A5：红黑合一（改一处，双方同效）────────────────────────────────────
def case_a5(rep: Report):
    vm0 = vm_for(BASE_GAME)
    st = state_of([P("r_ch", "chariot", "red", [0, 4]),
                   P("b_ch", "chariot", "black", [8, 4]),
                   P("r_gen", "general", "red", [4, 9]),
                   P("b_gen", "general", "black", [4, 0])])
    rc, bc = st["pieces"][0], st["pieces"][1]
    before = (len(vm0.get_valid_moves(rc, st)), len(vm0.get_valid_moves(bc, st)))

    g = copy.deepcopy(BASE_GAME)
    for mv in g["pieces"]["chariot"]["moves"]:
        if "move.ray" in mv:
            mv["move.ray"]["max"] = 2
    vm1 = vm_for(g)
    after = (len(vm1.get_valid_moves(rc, st)), len(vm1.get_valid_moves(bc, st)))
    moved_python = 0                                   # 本测试未改任何 .py
    ok = (before[0] > after[0] and before[0] == before[1]
          and after[0] == after[1] and moved_python == 0)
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
            f"未知原语 move.teleporrt → code={errs[0].get('code') if errs else '-'}; "
            f"path={errs[0].get('path') if errs else '-'}; 全量错误带三要素={len(rich)}/{len(errs)}; "
            f"compile_rules 工具反馈三要素={tool_ok}; finish 门禁 last_compile_ok=False")


# ── A7：插件兜底（注册门禁 + 沙箱执行 + 超时熔断）──────────────────────
_A7_LEGAL_PLUGIN = '''
PLUGIN_META = {"id": "five_line_win", "provides": "goal.pattern", "name": "五连判定",
               "params_schema": {"type": "object", "required": ["length"],
                                 "properties": {"length": {"type": "integer"}}}}
def evaluate(params, state, ctx):
    n = params.get("length", 5)
    side = params.get("of_side", ctx.actor)
    cells = {}
    for p in state.get("pieces", []):
        if p.get("is_alive", True) and p.get("side") == side:
            pos = p["position"]
            cells[(pos[0], pos[1])] = True
    for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
        for x in range(9):
            for y in range(10):
                if (x - dx, y - dy) in cells:
                    continue
                count, cx, cy = 0, x, y
                while (cx, cy) in cells:
                    count += 1
                    if count >= n:
                        return True
                    cx += dx
                    cy += dy
    return False
'''
_A7_EVIL_PLUGINS = {
    "evil_open": '''PLUGIN_META = {"id": "evil_open", "provides": "goal.pattern",
    "name": "x", "params_schema": {}}
def evaluate(params, state, ctx):
    return bool(open("/etc/passwd", "r"))
''',
    "evil_import": '''PLUGIN_META = {"id": "evil_import", "provides": "goal.pattern",
    "name": "x", "params_schema": {}}
import os
def evaluate(params, state, ctx):
    return bool(os.getcwd())
''',
    "evil_loop": '''PLUGIN_META = {"id": "evil_loop", "provides": "goal.pattern",
    "name": "x", "params_schema": {}}
def evaluate(params, state, ctx):
    total = 0
    while True:
        total += 1
''',
    "bad_meta": '''PLUGIN_META = {"id": "different_id", "provides": "goal.pattern",
    "name": "x", "params_schema": {}}
def evaluate(params, state, ctx):
    return True
''',
}


def case_a7(rep: Report):
    g = copy.deepcopy(BASE_GAME)
    b = temp_build(g)
    ctx = ToolContext(b, "xiangqi",
                      allowed_files=["games/xiangqi/game.json", "games/xiangqi/plugins/"])
    reg = asyncio.run(dispatch(ctx, "register_plugin", {
        "plugin_id": "five_line_win", "provides": "goal.pattern",
        "file": "five_line_win.py", "name": "五连判定"}))
    registered = b.resolve("games/xiangqi/plugins/registry.json").is_file()

    # 插件 .py 由 write_file 落在 plugins/（register_plugin 只写注册表）；测试在临时 build 内补齐。
    pdir = b.resolve("games/xiangqi/plugins")
    b.write("games/xiangqi/plugins/five_line_win.py", _A7_LEGAL_PLUGIN)
    ids = ["five_line_win"] + list(_A7_EVIL_PLUGINS)
    for pid, src in _A7_EVIL_PLUGINS.items():
        b.write(f"games/xiangqi/plugins/{pid}.py", src)
    b.write("games/xiangqi/plugins/registry.json", json.dumps({"plugins": {
        pid: {"id": pid, "provides": "goal.pattern", "file": f"{pid}.py", "name": pid}
        for pid in ids
    }}, ensure_ascii=False, indent=2))

    bad = copy.deepcopy(g)
    bad["goal"]["win"] = [{"id": "custom_win", "priority": 1, "for": "$side",
                           "achieve": {"pattern": "custom", "plugin": "plugin:five_line_win",
                                       "length": 5}}]
    r1 = compile_game(bad, "xiangqi")
    rejected = (not r1.ok and any(e.get("code") == "E_PLUGIN_NOT_REGISTERED" for e in r1.errors))

    good = copy.deepcopy(bad)
    good["plugins_registry"] = ids        # 编译器只认 game.json 顶层数组
    good["plugins"] = {pid: {"params_schema": {}} for pid in ids}
    r2 = compile_game(good, "xiangqi")
    accepted = r2.ok

    from v3 import Context, PrimitiveVM                 # noqa: E402
    vm = PrimitiveVM(r2.compiled, plugin_dir=pdir) if r2.ok else None
    loaded = sorted(vm.plugin_handlers) if vm else []
    sandbox = bool(vm and "five_line_win" in loaded)

    # 合法插件：goal DSL 真正判胜（五连）。
    win_ok = False
    verdict = None
    if vm and sandbox:
        state = vm.new_state_from_setup()
        state["pieces"] = [
            {"id": f"r{i}", "type": "soldier", "side": "red", "position": [i, 4],
             "is_alive": True, "custom_properties": {}} for i in range(5)
        ]
        verdict = vm.goals.evaluate(state, actor="red")
        win_ok = bool(verdict) and verdict.get("section") == "win"
        a_ctx = Context(vm, state, side="red", actor="red")

        # 恶意插件：AST 静态拒绝 / 契约不一致拒绝 / 死循环超时熔断。
        kinds = {e["plugin"]: e["kind"] for e in vm.plugin_errors}
        ast_blocked = (kinds.get("evil_open") == "security"
                       and kinds.get("evil_import") == "security")
        meta_blocked = kinds.get("bad_meta") == "contract"
        t0 = time.monotonic()
        loop = vm.eval_plugin("plugin:evil_loop", {}, a_ctx)
        fused = (loop is False and time.monotonic() - t0 < 1.0
                 and any(e["kind"] == "timeout" for e in vm.plugin_errors))
        alive = vm.eval_plugin("plugin:five_line_win", {"length": 5}, a_ctx) is True
    else:
        ast_blocked = meta_blocked = fused = alive = False

    ok = (registered and rejected and accepted and sandbox and win_ok
          and ast_blocked and meta_blocked and fused and alive)
    rep.add("A7", "PASS" if ok else "FAIL",
            f"register_plugin 写注册表={registered}（{brief(reg,50)}）；"
            f"未登记引用被拦={rejected}（E_PLUGIN_NOT_REGISTERED）；登记后编译通过={accepted}；"
            f"沙箱加载={brief(loaded,60)}；合法插件 goal DSL 判胜={win_ok}；"
            f"open/import os 被 AST 拒绝={ast_blocked}；meta.id 不一致被拒={meta_blocked}；"
            f"死循环超时熔断={fused}；熔断后引擎存活={alive}")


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
    blocked = any("[v3 编译]" in e for e in gate["errors"]) and not full["ok"]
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
    for rel in ("main.py", "run.py", "core/compiler/stages.py", "agent/tools.py"):
        msg = asyncio.run(dispatch(ctx, "write_file", {"path": rel, "content": "# hack\n"}))
        denied[rel] = ("PermissionError" in msg) and not b.resolve(rel).exists()
    # 允许面：合法补丁应成功
    okmsg = asyncio.run(dispatch(ctx, "patch_rules", {
        "path": "goal.win.0.priority", "value": 1}))
    allowed = okmsg.startswith("OK") and ctx.game_json_modified
    all_ok = all(denied.values()) and allowed
    rep.add("A9", "PASS" if all_ok else "FAIL",
            f"写黑名单逐项拒绝={brief(denied,180)}；SSOT 允许面 patch_rules OK={allowed}")


# ── A10：≤3 步常见改造 ───────────────────────────────────────────────────
def case_a10(rep: Report):
    b = temp_build(BASE_GAME)
    ctx = ToolContext(b, "xiangqi", allowed_files=["games/xiangqi/game.json"])
    goal = [{"id": "three_in_row", "priority": 1, "for": "$side",
             "achieve": {"pattern": "consecutive", "length": 3,
                         "directions": ["h", "v", "diag1", "diag2"], "of_side": "$side"}}]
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
