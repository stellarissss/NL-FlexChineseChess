#!/usr/bin/env python3
"""v4 通用性判例：同一套内核/引擎不写死棋种，靠 game.json 数据即可变成完全不同的玩法。

跑：python tools/test_v4_games.py
覆盖（全部只写 game.json，零 Python 改动）：
  · 五子棋（interaction=place）：空盘 225 落点、五连判胜、AI 会堵一手赢 / 会连五、耗时 <1s
  · 黑白棋（place + 翻转效果 + 落点限制 + 跳过回合）：翻转生效、history.flipped、
    无子可下自动跳过、终局子多者胜、AI 每手都翻转、会占角
  · 斗兽棋（move + 区域/等级吃子 + 进穴胜）：等级吃子/水陆限制、AI 会吃子、整局能走完
  · 引擎通用性：没有棋种名分支（同一 RulesEngine 跑三种玩法）
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.compiler import compile_game                  # noqa: E402
from core.lang.engine import RulesEngine                # noqa: E402
from v4_fixtures import FIXTURES, gomoku_game, othello_game  # noqa: E402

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


def mk(name: str, difficulty: str = "medium"):
    g = FIXTURES[name]()
    r = compile_game(g, name)
    assert r.ok, f"{name} 编译失败: {r.errors}"
    eng = RulesEngine({}, game=g, game_id=name)
    eng.set_difficulty(difficulty)
    return eng, eng.new_state()


# ── 五子棋 ─────────────────────────────────────────────────────────────
def t_gomoku():
    eng, st = mk("gomoku")
    check("gomoku.interaction", eng.interaction == "place", eng.interaction)
    acts = eng.legal_actions(st, side="red")
    check("gomoku.empty_board_225", len(acts) == 225, len(acts))
    check("gomoku.place_action_shape",
          all(a.get("type") == "place" and a.get("piece_type") == "stone" for a in acts))

    # 9 手连五：红 (0..4, 0) 竖着五连
    red_row = [[0, 0], [1, 0], [2, 0], [3, 0], [4, 0]]
    black_row = [[0, 9], [1, 9], [2, 9], [3, 9]]
    ended_at = None
    for i in range(9):
        side = "red" if i % 2 == 0 else "black"
        to = red_row[i // 2] if side == "red" else black_row[i // 2]
        eng.apply_action(st, {"type": "place", "to": to, "side": side,
                              "piece_type": "stone"})
        if st["game_status"]["state"] == "ended":
            ended_at = i + 1
            break
    check("gomoku.win_at_9", ended_at == 9
          and st["game_status"].get("winner") == "red"
          and st["game_status"].get("win_condition") == "five_in_row",
          (ended_at, st["game_status"]))

    # 再开局：AI 必须堵住对手的一手赢（黑四连两头，红落在 (7,7)）
    eng, st = mk("gomoku", "medium")
    for side, to in [("red", [7, 2]), ("black", [7, 3]), ("red", [0, 0]), ("black", [7, 4]),
                     ("red", [0, 1]), ("black", [7, 5]), ("red", [0, 2]), ("black", [7, 6])]:
        eng.apply_action(st, {"type": "place", "to": to, "side": side,
                              "piece_type": "stone"})
    t0 = time.perf_counter()
    a = eng.ai_action(st, "red")
    dt = (time.perf_counter() - t0) * 1000
    check("gomoku.ai_blocks", a is not None and a["to"] == [7, 7], a)
    check("gomoku.ai_under_1s", dt < 1000, f"{dt:.0f}ms")

    # AI 自己有一手赢时必须直接赢
    eng, st = mk("gomoku", "medium")
    for side, to in [("red", [7, 3]), ("black", [0, 0]), ("red", [7, 4]), ("black", [0, 1]),
                     ("red", [7, 5]), ("black", [0, 2]), ("red", [7, 6]), ("black", [1, 1])]:
        eng.apply_action(st, {"type": "place", "to": to, "side": side,
                              "piece_type": "stone"})
    a = eng.ai_action(st, "red")
    check("gomoku.ai_wins_now", a is not None and tuple(a["to"]) in ((7, 2), (7, 7)), a)

    # 自对弈：AI 互堵，能下满 14 手不分胜负（不再 10 手就被打穿）
    eng, st = mk("gomoku", "medium")
    times = []
    for _ in range(14):
        if st["game_status"]["state"] != "playing":
            break
        side = st["current_turn"]
        t0 = time.perf_counter()
        a = eng.ai_action(st, side)
        times.append((time.perf_counter() - t0) * 1000)
        eng.apply_action(st, a)
    check("gomoku.selfplay_survives_14", len(times) == 14 and len(
        [p for p in st["pieces"] if p.get("is_alive", True)]) == 14, len(times))
    check("gomoku.selfplay_under_1s", max(times) < 1000, f"max={max(times):.0f}ms")
    # 18×18+ 大盘落子类自对弈也必须在 1s 内（QA-LIVE-002 C1b：19×19 实测 1069.8ms）
    g19 = gomoku_game(19)
    r19 = compile_game(g19, "gomoku19")
    assert r19.ok, f"gomoku19 编译失败: {r19.errors}"
    eng19 = RulesEngine({}, game=g19, game_id="gomoku19")
    eng19.set_difficulty("hard")
    st19 = eng19.new_state()
    times19 = []
    for _ in range(8):
        if st19["game_status"]["state"] != "playing":
            break
        side = st19["current_turn"]
        t0 = time.perf_counter()
        a19 = eng19.ai_action(st19, side)
        times19.append((time.perf_counter() - t0) * 1000)
        if not a19:
            break
        eng19.apply_action(st19, a19)
    check("gomoku19.selfplay_under_1s", bool(times19) and max(times19) < 1000,
          f"max={max(times19):.0f}ms" if times19 else "no move")


# ── 黑白棋 ─────────────────────────────────────────────────────────────
def t_othello():
    eng, st = mk("othello")
    check("othello.interaction", eng.interaction == "place", eng.interaction)
    check("othello.setup_4", len(st["pieces"]) == 4, len(st["pieces"]))
    acts = eng.legal_actions(st, side="red")
    got = sorted(tuple(a["to"]) for a in acts)
    check("othello.opening_legal", got == [(2, 4), (3, 5), (4, 2), (5, 3)], got)

    # 落子 → 翻转 → history.flipped
    a = dict(acts[0])
    a["side"] = "red"
    eng.apply_action(st, a)
    sides = {p["id"]: p["side"] for p in st["pieces"]}
    hist = st["move_history"][-1]
    check("othello.flips", sides.get("b_disc_2") == "red", sides)
    check("othello.history_flipped", hist.get("flipped") == ["b_disc_2"], hist)
    check("othello.turn_passes", st["current_turn"] == "black", st["current_turn"])

    # 非法落点被拒（不翻子）
    bad = {"type": "place", "to": [0, 0], "side": "black", "piece_type": "disc"}
    try:
        eng.apply_action(st, bad)
        rejected = False
    except Exception:
        rejected = True
    check("othello.illegal_place_rejected", rejected)

    # 无子可下 → 自动跳过（turn.skip 表达式）
    # 局面：第 0 列 (0,1) 黑子被 (0,2..7) 红子夹死；第 7 列 (7,1) 黑子被 (7,2..7) 红子夹死。
    # 红先落 (0,0) 翻掉 (0,1)；此后黑方两列都被红子顶到边、没有任何落点 → 跳过 → 回到红方，
    # 而红方仍可落 (7,0)（不会被「双方皆无着」判终局）。
    eng2, st2 = mk("othello")
    def disc(pid, side, pos):
        return {"id": pid, "type": "disc", "side": side, "position": list(pos),
                "is_alive": True, "custom_properties": {}, "attrs": {"value": 1}}
    st2["pieces"] = [disc("b_l", "black", [0, 1]), disc("b_r", "black", [7, 1])]
    for y in range(2, 8):
        st2["pieces"].append(disc(f"r_l{y}", "red", [0, y]))
        st2["pieces"].append(disc(f"r_r{y}", "red", [7, y]))
    st2["current_turn"] = "red"
    eng2._begin_turn(st2, "red", eng2._make_runtime(st2))
    check("othello.skip_setup_black_stuck",
          not [a for a in eng2.legal_actions(st2, side="black")], "黑方不该有落点")
    eng2.apply_action(st2, {"type": "place", "to": [0, 0], "side": "red",
                            "piece_type": "disc"})
    check("othello.skip_when_no_move",
          st2["current_turn"] == "red"
          and any("被跳过" in (e.get("note") or "") for e in st2["move_history"]),
          (st2["current_turn"], st2["move_history"]))
    check("othello.after_skip_red_still_moves",
          st2["game_status"].get("state") == "playing"
          and [tuple(a["to"]) for a in eng2.legal_actions(st2, side="red")] == [(7, 0)],
          [tuple(a["to"]) for a in eng2.legal_actions(st2, side="red")])

    # AI 每一手都真的翻子；整局会走到 more_discs 终局
    eng3, st3 = mk("othello", "medium")
    times = []
    flips = []
    for _ in range(70):
        if st3["game_status"]["state"] != "playing":
            break
        side = st3["current_turn"]
        if not eng3.legal_actions(st3, side=side):
            break
        t0 = time.perf_counter()
        a = eng3.ai_action(st3, side)
        times.append((time.perf_counter() - t0) * 1000)
        eng3.apply_action(st3, a)
        flips.append(len(st3["move_history"][-1].get("flipped") or []))
    check("othello.ai_always_flips", len(flips) >= 10 and all(f > 0 for f in flips), flips)
    check("othello.ai_under_1s", times and max(times) < 1000,
          f"max={max(times):.0f}ms" if times else "no move")
    check("othello.game_ends_with_more_discs",
          st3["game_status"].get("state") == "ended"
          and st3["game_status"].get("win_condition") == "more_discs", st3["game_status"])
    # 占角：AI 有机会时会拿角（材料评估天然偏好角）
    eng4, st4 = mk("othello", "medium")
    took_corner = False
    for _ in range(30):
        if st4["game_status"]["state"] != "playing":
            break
        side = st4["current_turn"]
        legal = eng4.legal_actions(st4, side=side)
        if not legal:
            break
        a = eng4.ai_action(st4, side)
        eng4.apply_action(st4, a)
        if tuple(a["to"]) in ((0, 0), (0, 7), (7, 0), (7, 7)):
            took_corner = True
    check("othello.ai_takes_corner", took_corner)


# ── 斗兽棋 ─────────────────────────────────────────────────────────────
def t_doubeast():
    eng, st = mk("doubeast")
    check("doubeast.interaction", eng.interaction == "move", eng.interaction)
    check("doubeast.setup_12", len(st["pieces"]) == 12, len(st["pieces"]))
    acts = eng.legal_actions(st, side="red")
    moves = [a for a in acts if a.get("type") == "move"]
    check("doubeast.opening_legal", len(moves) == 6, len(moves))

    # 等级吃子：狼(4) 能吃 猫(2)，不能吃 象(8)；鼠(1) 能吃 象(8)
    def piece(pid, ptype, side, pos):
        return {"id": pid, "type": ptype, "side": side, "position": list(pos),
                "is_alive": True, "custom_properties": {},
                "attrs": dict(eng.rules.pieces[ptype].attrs, value=eng.rules.pieces[ptype].value)}

    st2 = eng.new_state()
    st2["pieces"] = [piece("r_wolf", "wolf", "red", [3, 4]),
                     piece("b_cat", "cat", "black", [3, 5]),
                     piece("b_elephant", "elephant", "black", [2, 4]),
                     piece("r_rat", "rat", "red", [4, 5]),
                     piece("r_elephant", "elephant", "red", [0, 1]),
                     piece("b_rat", "rat", "black", [1, 1])]
    st2["current_turn"] = "red"
    eng._begin_turn(st2, "red", eng._make_runtime(st2))
    acts2 = eng.legal_actions(st2, side="red")
    wolf_targets = {tuple(a["to"]) for a in acts2 if a.get("piece_id") == "r_wolf"}
    check("doubeast.can_eat_lower", (3, 5) in wolf_targets, sorted(wolf_targets))
    check("doubeast.cannot_eat_higher", (2, 4) not in wolf_targets, sorted(wolf_targets))
    rat_targets = {tuple(a["to"]) for a in acts2 if a.get("piece_id") == "r_rat"}
    check("doubeast.rat_eats_elephant", (2, 4) not in rat_targets)  # 相邻的是狼? 用下面显式场景

    # 鼠吃象（相邻）
    st3 = eng.new_state()
    st3["pieces"] = [piece("r_rat", "rat", "red", [3, 4]),
                     piece("b_elephant", "elephant", "black", [3, 5]),
                     piece("b_rat", "rat", "black", [6, 0])]
    st3["current_turn"] = "red"
    eng._begin_turn(st3, "red", eng._make_runtime(st3))
    t3 = {tuple(a["to"]) for a in eng.legal_actions(st3, side="red")
          if a.get("piece_id") == "r_rat"}
    check("doubeast.rat_can_eat_elephant", (3, 5) in t3, sorted(t3))

    # 进对方兽穴即胜（红子走到 [3,0]）
    st4 = eng.new_state()
    st4["pieces"] = [piece("r_wolf", "wolf", "red", [3, 1]),
                     piece("b_rat", "rat", "black", [6, 8])]
    st4["current_turn"] = "red"
    eng._begin_turn(st4, "red", eng._make_runtime(st4))
    eng.apply_action(st4, {"type": "move", "piece_id": "r_wolf", "to": [3, 0], "side": "red"})
    check("doubeast.den_win", st4["game_status"].get("state") == "ended"
          and st4["game_status"].get("winner") == "red"
          and st4["game_status"].get("win_condition") == "den_reached", st4["game_status"])

    # AI：有机会吃子时会吃
    eng2, _ = mk("doubeast", "hard")
    st5 = eng2.new_state()
    st5["pieces"] = [piece("r_wolf", "wolf", "red", [3, 4]),
                     piece("b_cat", "cat", "black", [3, 5]),
                     piece("b_rat", "rat", "black", [6, 0])]
    st5["current_turn"] = "red"
    eng2._begin_turn(st5, "red", eng2._make_runtime(st5))
    a = eng2.ai_action(st5, "red")
    check("doubeast.ai_captures", a is not None and a.get("piece_id") == "r_wolf"
          and a.get("to") == [3, 5], a)

    # 整局：AI 自对弈能走出吃子并在 120 手内分出胜负
    eng3, st6 = mk("doubeast", "hard")
    times, caps = [], 0
    for _ in range(120):
        if st6["game_status"]["state"] != "playing":
            break
        side = st6["current_turn"]
        t0 = time.perf_counter()
        a = eng3.ai_action(st6, side)
        times.append((time.perf_counter() - t0) * 1000)
        if not a:
            break
        eng3.apply_action(st6, a)
        if st6["move_history"][-1].get("captured"):
            caps += 1
    check("doubeast.selfplay_captures", caps >= 1, caps)
    check("doubeast.ai_under_1s", times and max(times) < 1000,
          f"max={max(times):.0f}ms" if times else "")


# ── 校验门禁：开局即终局 / 对局卡死诊断 / 空盘落子棋不误报 ──────────────
def _mk_selftest_root(game: dict) -> Path:
    """造一个最小可跑构建根：只放 core / games/xiangqi / tools/selftest.py。"""
    root = Path(tempfile.mkdtemp(prefix="v4g-sf-"))
    shutil.copytree(ROOT / "core", root / "core",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (root / "tools").mkdir()
    shutil.copy(ROOT / "tools/selftest.py", root / "tools/selftest.py")
    gdir = root / "games" / "xiangqi"
    gdir.mkdir(parents=True)
    shutil.copy(ROOT / "games/xiangqi/engine.py", gdir / "engine.py")
    size = (game.get("board") or {}).get("size") or [9, 10]
    m = json.loads((ROOT / "games/xiangqi/manifest.json").read_text(encoding="utf-8"))
    m.update({"name": (game.get("meta") or {}).get("name") or "夹具棋",
              "width": int(size[0]), "height": int(size[1]),
              "interaction": "place" if any(p.get("place") for p in
                                            (game.get("pieces") or {}).values()) else "move"})
    (gdir / "manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    (gdir / "game.json").write_text(json.dumps(game, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    return root


def _run_selftest(root: Path, plies: int = 8) -> dict:
    p = subprocess.run(
        [sys.executable, str(ROOT / "tools/selftest.py"), str(root), "xiangqi", str(plies)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    out = (p.stdout or "").strip().splitlines()
    if not out:
        return {"ok": None, "errors": [f"selftest 无输出: {(p.stderr or '')[-200:]}"]}
    try:
        return json.loads(out[-1])
    except Exception as e:
        return {"ok": None, "errors": [f"selftest 输出非 JSON: {e}: {out[-1][:160]}"]}


def _count_sides(expr_side: str = "side") -> dict:
    """count(pieces where it.side == side) 的表达式（测试小游戏用）。"""
    return {"count": [{"var": "pieces"},
                      {"==": [{"var": "it.side"}, {"var": expr_side}]}]}


def t_validation_gates():
    # (1) 空盘落子棋不是「对局卡死」误报：五子棋 15×15 开局 225 个合法落点
    d_ok = _run_selftest(_mk_selftest_root(gomoku_game()), 8)
    check("selftest.gomoku_empty_place_ok",
          d_ok.get("ok") is True and not d_ok.get("errors"), d_ok.get("errors"))
    # (2) 开局即终局（goal.when 开局恒真，类似 C2 黑白棋「ofter.over 开局即 true」）→ 硬错误
    bad = gomoku_game(5)
    bad["goal"]["win"] = [{"id": "always_on", "priority": 1, "for": "$side", "when": True}]
    d_bad = _run_selftest(_mk_selftest_root(bad), 4)
    errs_bad = " ".join(d_bad.get("errors") or [])
    check("selftest.opening_terminal_blocked",
          d_bad.get("ok") is False and "开局即终局" in errs_bad, errs_bad[:200])
    # (3) 对局卡死 + 可行动作诊断（N1 五子棋草稿：interaction 留在 move 且空 setup）
    stuck = gomoku_game(5)
    stuck["pieces"]["stone"].pop("place")
    stuck["pieces"]["stone"]["moves"] = []
    d_stuck = _run_selftest(_mk_selftest_root(stuck), 4)
    errs_stuck = " ".join(d_stuck.get("errors") or [])
    check("selftest.stuck_has_hint",
          d_stuck.get("ok") is False and "对局卡死" in errs_stuck
          and "interaction" in errs_stuck and "place" in errs_stuck, errs_stuck[:240])
    # (4) turn.legal 恒假把动作全过滤 → 诊断指向 turn.legal
    filt = gomoku_game(5)
    filt["turn"]["legal"] = False
    d_filt = _run_selftest(_mk_selftest_root(filt), 4)
    errs_filt = " ".join(d_filt.get("errors") or [])
    check("selftest.stuck_hint_turn_legal",
          d_filt.get("ok") is False and "turn.legal" in errs_filt, errs_filt[:240])
    # (5) 首手即终局（C2 类缺陷的另一形态）→ 硬错误（ENG-P0-026：原为 warning 放行）
    tiny = {
        "_schema": "v4", "meta": {"name": "tiny-two", "version": "4.0.0"},
        "board": {"size": [3, 3]},
        "defs": {},
        "pieces": {"stone": {"labels": {"red": "●", "black": "○"}, "value": 1,
                             "place": True}},
        "setup": {"pieces": [{"id": "r1", "type": "stone", "side": "red",
                              "position": [0, 0]}]},
        "turn": {"order": ["red", "black"], "first": "red", "action_points": 1},
        "goal": {"win": [{"id": "two_stones", "priority": 1, "for": "$side",
                          "when": {">=": [_count_sides(), 2]}}],
                 "lose": [], "draw": []},
        "effects": [],
        "ai": {"difficulty": "medium", "human_side": "red"},
    }
    d_early = _run_selftest(_mk_selftest_root(tiny), 4)
    errs_early = " ".join(d_early.get("errors") or [])
    warns_early = " ".join(d_early.get("warnings") or [])
    check("selftest.early_end_blocked",
          d_early.get("ok") is False and "首手就分出胜负" in errs_early,
          (d_early.get("ok"), errs_early[:240]))
    check("selftest.early_end_not_double_reported",
          "分出胜负" not in warns_early, warns_early[:200])
    check("selftest.early_end_gives_eval_rule_hint",
          "eval_rule" in errs_early and "goal.when" in errs_early
          and "过易或恒真" in errs_early, errs_early[:400])
    # 文案必须棋种无关（通用校验，不针对某个棋种）
    check("selftest.early_end_game_agnostic",
          all(w not in errs_early for w in ("黑白棋", "五子棋", "象棋", "斗兽棋",
                                            "翻转棋", "连珠")), errs_early[:400])
    # (6) validate 层：开局即终局 → run_validation 返回 ok=False + 明确文案
    import asyncio
    from agent.workspace import Build
    from agent.validate import run_validation
    root6 = _mk_selftest_root(bad)
    b6 = Build("v4g-validate", root6)
    b6.base_hashes = {}
    res6 = asyncio.run(run_validation(b6, "xiangqi", deep=False))
    check("validate.opening_terminal_error",
          res6.get("ok") is False
          and any("开局即终局" in e for e in (res6.get("errors") or [])),
          res6.get("errors"))


# ── 快速通道 finish 不得绕过规则自检（ENG-P0-014）──────────────────────
def t_fast_path_gate():
    """fast 通道（仅字段值替换）也必须过「开局即终局」硬校验与首手终局告警。

    漏洞（ENG-P0-012 遗留）：_finish 的 fast 分支直接 res={"ok":True} 跳过
    _validate/selftest；只要改动能走快速通道，胜负条件缺陷就能绕过新硬校验。
    """
    import asyncio
    import time as _t
    import agent.runtime as rt
    from agent.workspace import Build, _hash_tree
    from agent.tools import ToolContext, is_fast_path

    good = gomoku_game(9)

    def _fast_ctx(root: Path, new_game: dict, summary: str):
        b = Build("fast-test", root)
        b.base_hashes = _hash_tree(root)
        # 草稿只改 game.json 的字段值（模拟「仅字段值替换」的快速通道改动）
        b.write("games/xiangqi/game.json",
                json.dumps(new_game, ensure_ascii=False, indent=2))
        ctx = ToolContext(b, "xiangqi")
        ctx.summary = summary
        ctx.fast_path_eligible = True
        ctx.rules_modified = True
        ctx.last_compile_ok = True
        ctx.py_written = False
        return b, ctx

    # (1) fast 通道 + 开局即终局（goal.when 恒真）→ 必须被拦，不发布
    root_bad = _mk_selftest_root(good)
    bad = json.loads(json.dumps(good))
    bad["goal"]["win"] = [{"id": "always_on", "priority": 1, "for": "$side", "when": True}]
    b_bad, ctx_bad = _fast_ctx(root_bad, bad, "把胜利条件改成永远成立")
    fast_ok = is_fast_path(ctx_bad)
    ar = rt.AgentRuntime()
    ar.build = b_bad
    ar.game_id = "xiangqi"
    ar.deadline = _t.time() + 100
    published = []
    orig_pub = rt.AgentRuntime._publish

    async def fake_pub(self, session, summary):
        published.append(summary)

    rt.AgentRuntime._publish = fake_pub
    try:
        msg_bad = asyncio.run(ar._finish(ctx_bad, None))
    finally:
        rt.AgentRuntime._publish = orig_pub
    check("fast_gate.is_fast_path_true", fast_ok is True, fast_ok)
    check("fast_gate.opening_terminal_blocked",
          msg_bad.startswith("FAILED") and "开局即终局" in msg_bad
          and ctx_bad.finished is False and published == []
          and ar.validation.get("ok") is False,
          (msg_bad[:160], published, ar.validation.get("ok")))

    # (2) fast 通道 + 正常字段值替换 → 仍成功发布，且耗时可接受（不杀快速通道）
    root_ok = _mk_selftest_root(good)
    g2 = json.loads(json.dumps(good))
    g2["meta"]["description"] = "五子棋 v2（只改描述字段）"
    b_ok, ctx_ok = _fast_ctx(root_ok, g2, "改了玩法描述")
    ar2 = rt.AgentRuntime()
    ar2.build = b_ok
    ar2.game_id = "xiangqi"
    ar2.deadline = _t.time() + 100
    published2 = []

    async def fake_pub2(self, session, summary):
        published2.append(summary)

    rt.AgentRuntime._publish = fake_pub2
    t0 = _t.time()
    try:
        msg_ok = asyncio.run(ar2._finish(ctx_ok, None))
    finally:
        rt.AgentRuntime._publish = orig_pub
    dt = _t.time() - t0
    check("fast_gate.normal_fast_replace_publishes",
          msg_ok.startswith("OK 已发布（快速通道") and published2 == ["改了玩法描述"]
          and ar2.validation.get("fast_rule_check") is True,
          (msg_ok[:120], published2))
    check("fast_gate.normal_fast_replace_fast_enough", dt < 8.0, f"{dt:.2f}s")

    # (3) fast 通道 + 首手即终局 → 硬错误拦下不发布（ENG-P0-026 前只是 warning）
    tiny = {
        "_schema": "v4", "meta": {"name": "tiny-two", "version": "4.0.0"},
        "board": {"size": [3, 3]}, "defs": {},
        "pieces": {"stone": {"labels": {"red": "●", "black": "○"}, "value": 1,
                             "place": True}},
        "setup": {"pieces": [{"id": "r1", "type": "stone", "side": "red",
                              "position": [0, 0]}]},
        "turn": {"order": ["red", "black"], "first": "red", "action_points": 1},
        "goal": {"win": [{"id": "two_stones", "priority": 1, "for": "$side",
                          "when": {">=": [_count_sides(), 2]}}],
                 "lose": [], "draw": []},
        "effects": [],
        "ai": {"difficulty": "medium", "human_side": "red"},
    }
    tiny2 = json.loads(json.dumps(tiny))
    tiny2["meta"]["version"] = "4.0.1"
    root_t = _mk_selftest_root(tiny)
    b_t, ctx_t = _fast_ctx(root_t, tiny2, "改了版本号")
    ar3 = rt.AgentRuntime()
    ar3.build = b_t
    ar3.game_id = "xiangqi"
    ar3.deadline = _t.time() + 100
    published3 = []

    async def fake_pub3(self, session, summary):
        published3.append(summary)

    rt.AgentRuntime._publish = fake_pub3
    try:
        msg_t = asyncio.run(ar3._finish(ctx_t, None))
    finally:
        rt.AgentRuntime._publish = orig_pub
    check("fast_gate.early_end_blocked",
          msg_t.startswith("FAILED") and "首手就分出胜负" in msg_t
          and ctx_t.finished is False and published3 == []
          and ar3.validation.get("ok") is False,
          (msg_t[:200], published3))
    # 可观测性（ENG-P0-026）：fast 通道被拦时也留下 validations 摘要
    check("fast_gate.early_end_recorded_in_validations",
          any(v.get("tool") == "finish" and v.get("ok") is False
              and any("首手就分出胜负" in e for e in (v.get("errors") or []))
              for v in (ar3.validations or [])),
          ar3.validations)


# ── 落点软警告：place 棋子没写 place_targets（ENG-P0-017）───────────────
def _place_games():
    """三份只差 place_targets / moves 的五子棋 5×5：软警告的对照组。"""
    def _regions_and_empty(defs):
        defs["empty_cells"] = {"params": [], "doc": "棋盘上所有空格",
                               "body": {"filter": [{"region": "board"},
                                                   {"==": [{"piece_at": {"var": "it"}},
                                                           None]}]}}

    # a) 显式 place_targets（=交付版五子棋写法）：不告警
    a = gomoku_game(5)
    _regions_and_empty(a["defs"])
    a["pieces"]["stone"]["place_targets"] = {"empty_cells": {}}
    # b) 无 place_targets、无 moves（=夹具五子棋：放哪都行）：只给软提示
    b = gomoku_game(5)
    # c) 有 place、无 place_targets、还写了 moves（=QA-LIVE-003 C2 黑白棋草稿）：
    #    强提示（几乎一定是把 place 当移动类棋子写了）
    c = gomoku_game(5)
    _regions_and_empty(c["defs"])
    c["pieces"]["stone"]["moves"] = [{"empty_cells": {}}]
    return a, b, c


def t_place_target_warning():
    a, b, c = _place_games()

    def _has_warn(d: dict, needle: str) -> bool:
        return any(needle in w for w in (d.get("warnings") or []))

    da = _run_selftest(_mk_selftest_root(a), 4)
    check("place_warn.targets_declared_no_warn",
          da.get("ok") is True and not _has_warn(da, "place_targets"),
          da.get("warnings"))

    db = _run_selftest(_mk_selftest_root(b), 4)
    check("place_warn.no_targets_soft_warning",
          db.get("ok") is True and _has_warn(db, "place_targets")
          and _has_warn(db, "所有空格都是合法落点")
          and not db.get("errors"), (db.get("ok"), db.get("warnings")))

    # c) place + 非空 moves：ENG-P0-024 起是硬错误（旧版只给一条软警告）
    dc = _run_selftest(_mk_selftest_root(c), 4)
    errs_c = " ".join(dc.get("errors") or [])
    check("place_warn.place_with_moves_now_hard_error",
          dc.get("ok") is False and "同时声明了 place 与 moves" in errs_c,
          (dc.get("ok"), errs_c[:200]))
    # 去重：同一条不再以软警告重复出现（硬错误已经把字段/后果/修法说全）
    check("place_warn.place_with_moves_no_dup_warning",
          not _has_warn(dc, "还写了 moves") and not _has_warn(dc, "place_targets"),
          dc.get("warnings"))

    # 软警告不拦发布：validate 层看到 ok=True（只把 warning 带给上层）
    import asyncio
    from agent.workspace import Build
    from agent.validate import run_validation
    rootb = _mk_selftest_root(b)
    bb = Build("v4g-place-warn", rootb)
    bb.base_hashes = {}
    resb = asyncio.run(run_validation(bb, "xiangqi", deep=False))
    check("place_warn.does_not_block_validate",
          resb.get("ok") is True
          and any("place_targets" in str(w) for w in (resb.get("warnings") or [])),
          (resb.get("ok"), str(resb.get("warnings"))[:200]))
    # 硬错误必须拦发布：validate 层 ok=False 且带上新文案
    rootc = _mk_selftest_root(c)
    bc = Build("v4g-place-moves", rootc)
    bc.base_hashes = {}
    resc = asyncio.run(run_validation(bc, "xiangqi", deep=False))
    check("place_warn.place_moves_blocks_validate",
          resc.get("ok") is False
          and any("同时声明了 place 与 moves" in e for e in (resc.get("errors") or [])),
          (resc.get("ok"), str(resc.get("errors"))[:200]))


# ── 落点共线软告警（ENG-P0-020：嵌套 map 遮蔽 it/idx 的兜底）──────────────
def _fixed_targets_game(cells, size: int = 5) -> dict:
    """place 类 5×5 五子棋，落点只给 cells（模拟嵌套 map 遮蔽后的退化落点）。"""
    g = gomoku_game(size)
    g["defs"]["fixed_targets"] = {"params": [], "doc": "固定落点（夹具）", "body": cells}
    g["pieces"]["stone"]["place_targets"] = {"fixed_targets": {}}
    return g


def t_place_collinear_warning():
    def _has_warn(d: dict, needle: str) -> bool:
        return any(needle in w for w in (d.get("warnings") or []))

    # ① 只用主对角 3 格 → 软告警出现，且 ok=True（只警告不拦）
    diag = _fixed_targets_game([[0, 0], [1, 1], [2, 2]])
    dd = _run_selftest(_mk_selftest_root(diag), 4)
    check("place_collinear.diag3_warning",
          dd.get("ok") is True and _has_warn(dd, "开局合法落点全部共线")
          and _has_warn(dd, "主对角线") and _has_warn(dd, "3 点")
          and _has_warn(dd, "region") and not dd.get("errors"),
          (dd.get("ok"), dd.get("warnings"), dd.get("errors")))

    # ①b 整列 4 点（x 全相同）→ 同样告警（文案点明竖线）
    col = _fixed_targets_game([[0, 0], [0, 1], [0, 2], [0, 3]])
    dc = _run_selftest(_mk_selftest_root(col), 4)
    check("place_collinear.column_warning",
          dc.get("ok") is True and _has_warn(dc, "开局合法落点全部共线")
          and _has_warn(dc, "竖线") and _has_warn(dc, "4 点"),
          (dc.get("ok"), dc.get("warnings")))

    # ①c 只剩 2 点（必然共线）→ 不告警（<3 点，避免噪音）
    two = _fixed_targets_game([[0, 0], [1, 1]])
    d2 = _run_selftest(_mk_selftest_root(two), 4)
    check("place_collinear.two_points_no_warn",
          not _has_warn(d2, "开局合法落点全部共线"), d2.get("warnings"))

    # ② 正常 place 全盘（夹具五子棋 15×15）→ 无此告警
    full = _run_selftest(_mk_selftest_root(gomoku_game()), 4)
    check("place_collinear.full_board_no_warn",
          full.get("ok") is True and not _has_warn(full, "开局合法落点全部共线"),
          full.get("warnings"))

    # ③ 象棋 v4（interaction=move，车/炮沿直线走）→ 零告警（不误报走子类）
    xq = json.loads((ROOT / "games/xiangqi/game.json").read_text(encoding="utf-8"))
    dx = _run_selftest(_mk_selftest_root(xq), 6)
    check("place_collinear.xiangqi_zero_warnings",
          dx.get("ok") is True and not (dx.get("warnings") or [])
          and not (dx.get("errors") or []),
          (dx.get("ok"), dx.get("warnings"), dx.get("errors")))

    # ④ 落子类棋子显式写 moves: []（空数组 = 不能移动）→ 不是新硬错误（ENG-P0-024），
    #    落点全盘时也不误报共线
    cgame = gomoku_game(5)
    cgame["pieces"]["stone"]["moves"] = []
    dcg = _run_selftest(_mk_selftest_root(cgame), 4)
    check("place_collinear.empty_moves_not_flagged",
          dcg.get("ok") is True and not _has_warn(dcg, "开局合法落点全部共线")
          and not (dcg.get("errors") or []),
          (dcg.get("ok"), dcg.get("warnings"), dcg.get("errors")))


# ── 引擎通用性：三种玩法同一套内核/引擎 ────────────────────────────────
def t_engine_generic():
    src = (ROOT / "core/lang/engine.py").read_text(encoding="utf-8")
    # 兼容旧调用点的别名（engine.chess_ai = self）不是棋种分支，扫描前剔掉再查棋规词
    scan = "\n".join(ln for ln in src.splitlines() if "chess_ai" not in ln).lower()
    bad = [w for w in ("xiangqi", "chariot", "cannon", "soldier", "elephant",
                       "advisor", "horse", "jiang", "chess") if w in scan]
    check("engine.no_chess_hardcode", not bad, bad)
    # 同一 RulesEngine 类跑三种玩法（用 玩法交互 / 棋子种类数 / 棋盘尺寸 / 阵营 区分）
    kinds = set()
    for name in FIXTURES:
        eng, st = mk(name)
        kinds.add((eng.interaction, len(eng.rules.pieces), (eng.width, eng.height),
                   tuple(sorted(eng.sides))))
    check("engine.same_class_three_games", len(kinds) == 3, kinds)


# ── 静默语义错误 → 显式报错（ENG-P0-022）────────────────────────────────
def t_semantic_errors_explicit():
    """开局无合法动作 / goal 里的列表算术 → selftest 必须硬拦并给出可执行提示。"""
    # (1) C2 类：落点 def 恒空（ray pass=false 的后果）→「开局没有任何合法动作」硬错误
    #     othello 夹具带 turn.skip（与 C2 草稿同形）：错误里要说明 skip 救不了 + ray 提示
    noact = othello_game()
    noact["defs"]["legal_place"]["body"] = []
    d = _run_selftest(_mk_selftest_root(noact), 4)
    errs = " ".join(d.get("errors") or [])
    check("selftest.opening_no_action_blocked",
          d.get("ok") is False and "开局没有任何合法动作" in errs, errs[:240])
    check("selftest.opening_no_action_hints",
          "turn.skip" in errs and "ray" in errs and "place_targets" in errs, errs[:300])

    # (2) 单方无动作（turn.legal 只对 black 恒假）不是「双方都没动作」→ 不得误报
    one = gomoku_game(5)
    one["turn"]["legal"] = {"if": [{"==": [{"var": "side"}, "black"]}, False, True]}
    d_one = _run_selftest(_mk_selftest_root(one), 4)
    errs_one = " ".join(d_one.get("errors") or [])
    check("selftest.single_side_no_action_not_flagged",
          "开局没有任何合法动作" not in errs_one, errs_one[:240])

    # (3) 正常黑白棋（turn.skip 自动跳过无子可下一方）→ 零误报
    d_ok = _run_selftest(_mk_selftest_root(othello_game()), 4)
    check("selftest.othello_skip_no_false_positive",
          d_ok.get("ok") is True and not d_ok.get("errors"), d_ok.get("errors"))

    # (4) C1 类：goal.when 里做列表算术/比较 → evaluate_goals 会静默吞掉 LangError，
    #     goal_lang_errors 必须把原始错误硬报出来（开局就成立）
    bad = gomoku_game(5)
    bad["goal"]["win"] = [{
        "id": "list_ge", "priority": 1, "for": "$side",
        "when": {">=": [{"filter": [{"var": "pieces"},
                                    {"==": [{"var": "it.side"}, {"var": "side"}]}]}, 1]},
    }]
    d_bad = _run_selftest(_mk_selftest_root(bad), 4)
    errs_bad = " ".join(d_bad.get("errors") or [])
    check("selftest.goal_lang_error_blocked",
          d_bad.get("ok") is False and "语义错误" in errs_bad
          and "goal.win" in errs_bad and "列表" in errs_bad, errs_bad[:300])

    # (5) 只在走子后才触发的语义错误（C1 实案：≥2 子才会走到 line.len）→ 走子探针要抓到
    late = gomoku_game(5)
    late["goal"]["win"] = [{
        "id": "late_err", "priority": 1, "for": "$side",
        "when": {"if": [{">": [{"len": {"var": "pieces"}}, 1]},
                        {">=": [{"filter": [{"var": "pieces"},
                                            {"==": [{"var": "it.side"}, {"var": "side"}]}]}, 1]},
                        False]},
    }]
    d_late = _run_selftest(_mk_selftest_root(late), 4)
    errs_late = " ".join(d_late.get("errors") or [])
    check("selftest.goal_lang_error_after_move",
          d_late.get("ok") is False and "语义错误" in errs_late
          and "goal.win" in errs_late, errs_late[:300])


# ── place + moves 硬拦截（ENG-P0-024 · QA-LIVE-006 C2/C2b 黑白棋）──────────
def _oth_mixed(where: str = "top") -> dict:
    """黑白棋夹具 + pieces.disc.moves（复现 C2 的混合写法）。

    C2 交付：pieces.stone.place=true 且 moves=[rev.legal_targets]（把落点表当走法表），
    顶层 place_targets 也是同一个 def → 合法动作 12（4 place + 8 move）。
    """
    g = othello_game()
    targets = g["pieces"]["disc"].pop("place_targets")
    if where == "top":
        g["place_targets"] = targets          # C2 原样：顶层 place_targets（旧 warning 静默）
    else:
        g["pieces"]["disc"]["place_targets"] = targets
    g["pieces"]["disc"]["moves"] = [{"legal_place": {"side": {"var": "side"}}}]
    return g


def t_place_moves_gate():
    # (0) 先确认夹具真的复现了 C2 的混合动作（4 place + 8 move = 12）
    mg = _oth_mixed("top")
    rc = compile_game(mg, "othmix")
    assert rc.ok, rc.errors
    eng = RulesEngine({}, game=mg, game_id="othmix")
    acts = eng.legal_actions(eng.new_state(), side="red")
    by_type = {}
    for a in acts:
        by_type[a.get("type")] = by_type.get(a.get("type"), 0) + 1
    check("place_moves.fixture_reproduces_c2",
          by_type.get("place") == 4 and by_type.get("move") == 8 and len(acts) == 12,
          by_type)

    # (1) C2 原样（顶层 place_targets 存在 → 旧 place_target_warnings 完全静默）→ 硬错误
    d = _run_selftest(_mk_selftest_root(mg), 4)
    errs = " ".join(d.get("errors") or [])
    check("place_moves.c2_shape_blocked",
          d.get("ok") is False and len(d.get("errors") or []) == 1
          and "同时声明了 place 与 moves" in errs, (d.get("ok"), errs[:200]))
    check("place_moves.error_names_field",
          "pieces.disc.place=true" in errs and "pieces.disc.moves 非空" in errs,
          errs[:200])
    check("place_moves.error_states_consequence",
          "type=place" in errs and "type=move" in errs and "合法点" in errs
          and "提示点翻倍" in errs and "on_place" in errs and "不翻子" in errs,
          errs[:300])
    check("place_moves.error_gives_fix",
          "拆成两个" in errs and "piece type" in errs and "place_targets" in errs
          and "turn.legal" in errs, errs[:300])
    # 文案必须棋种无关：校验收到的 Agent 是通用的，消息里不得出现具体棋种名
    check("place_moves.error_is_game_agnostic",
          all(w not in errs for w in ("黑白棋", "五子棋", "象棋", "斗兽棋",
                                      "翻转棋", "连珠", "黑白")), errs[:300])
    # 去重：硬错误报出时不再重复同一条软警告
    check("place_moves.no_dup_warning", not (d.get("warnings") or []),
          d.get("warnings"))

    # (2) 棋子级 place_targets + moves（同一缺陷的另一形态）→ 同样硬拦
    mp = _oth_mixed("piece")
    d2 = _run_selftest(_mk_selftest_root(mp), 4)
    errs2 = " ".join(d2.get("errors") or [])
    check("place_moves.piece_targets_shape_blocked",
          d2.get("ok") is False and "同时声明了 place 与 moves" in errs2, errs2[:200])

    # (3) moves 是空列表 [] → 视为无 moves，不报错（也不告警：disc 有 place_targets）
    ot = othello_game()
    ot["pieces"]["disc"]["moves"] = []
    d3 = _run_selftest(_mk_selftest_root(ot), 4)
    check("place_moves.empty_moves_ok",
          d3.get("ok") is True and not (d3.get("errors") or [])
          and not (d3.get("warnings") or []), (d3.get("ok"), d3.get("errors"),
                                               d3.get("warnings")))

    # (4) 不误伤：place 且无 moves 键（五子棋类）：无 error（沿用既有 place_targets 软提示）
    dg = _run_selftest(_mk_selftest_root(gomoku_game()), 4)
    check("place_moves.gomoku_not_flagged",
          dg.get("ok") is True and not (dg.get("errors") or [])
          and not any("place 与 moves" in w for w in (dg.get("warnings") or [])),
          (dg.get("ok"), dg.get("errors"), dg.get("warnings")))

    # (5) 不误伤：纯走子类（斗兽棋 place 缺省）→ 0 error / 0 warning
    from v4_fixtures import doubeast_game
    dd = _run_selftest(_mk_selftest_root(doubeast_game()), 4)
    check("place_moves.doubeast_zero_error_warning",
          dd.get("ok") is True and not (dd.get("errors") or [])
          and not (dd.get("warnings") or []),
          (dd.get("ok"), dd.get("errors"), dd.get("warnings")))

    # (6) 不误伤：仓库现网象棋 game.json → 0 error / 0 warning
    xq = json.loads((ROOT / "games/xiangqi/game.json").read_text(encoding="utf-8"))
    dx = _run_selftest(_mk_selftest_root(xq), 6)
    check("place_moves.xiangqi_zero_error_warning",
          dx.get("ok") is True and not (dx.get("errors") or [])
          and not (dx.get("warnings") or []),
          (dx.get("ok"), dx.get("errors"), dx.get("warnings")))


# ── eval_rule：Agent 只读求值工具（ENG-P0-026）────────────────────────────
def t_eval_rule_tool():
    """eval_rule 工具：在开局/活局局面上编译求值任意表达式（直击 LIVE-007 C2 失败模式）。"""
    import asyncio
    from agent.workspace import Build
    from agent.tools import ToolContext, dispatch

    root = _mk_selftest_root(gomoku_game())
    b = Build("v4g-eval-rule", root)
    ctx = ToolContext(b, "xiangqi")

    def call(args: dict):
        txt = asyncio.run(dispatch(ctx, "eval_rule", args))
        try:
            return json.loads(txt)
        except Exception:
            return {"raw": txt}

    # (1) 五子棋空盘落点数：len(filter(region("board"), piece_at(it)==null)) == 225
    r = call({"expr": {"len": {"filter": [
        {"region": "board"}, {"==": [{"piece_at": {"var": "it"}}, None]}]}}})
    check("eval_rule.empty_cells_len",
          r.get("ok") is True and r.get("value") == 225 and r.get("scope") == "opening", r)
    # (2) 不存在的变量 → ok=false + error + suggestion(hint)
    r2 = call({"expr": {"var": "no_such_var"}})
    check("eval_rule.unknown_var_error",
          r2.get("ok") is False and "E_REF_UNRESOLVED" in str(r2.get("error"))
          and bool(r2.get("hint")), r2)
    # (3) 不存在的算子/def → E_PRIMITIVE_UNKNOWN + hint（含相近名字建议）
    r3 = call({"expr": {"no_such_op": {}}})
    check("eval_rule.unknown_op_error",
          r3.get("ok") is False and "E_PRIMITIVE_UNKNOWN" in str(r3.get("error"))
          and bool(r3.get("hint")), r3)
    # (4) bindings 覆盖/补充根作用域变量
    r4 = call({"expr": {"+": [{"var": "a"}, {"var": "b"}]},
               "bindings": {"a": 2, "b": 3}})
    check("eval_rule.bindings", r4.get("ok") is True and r4.get("value") == 5, r4)
    # (5) simulate：落子后求值（纯读，不改局面）
    r5 = call({"expr": {"simulate": [
        {"type": "place", "to": [0, 0], "side": "red"},
        {"==": [{"piece_at": {"pos": [0, 0]}}, None]}]}})
    check("eval_rule.simulate_expr", r5.get("ok") is True and r5.get("value") is False, r5)
    # (6) 缺 expr → ok=false
    r6 = call({})
    check("eval_rule.missing_expr",
          r6.get("ok") is False and "expr" in str(r6.get("error")), r6)
    # (7) 只读：不动写计数 / 编译门禁 / 文件
    before = (root / "games/xiangqi/game.json").read_text(encoding="utf-8")
    call({"expr": {"var": "nope"}})
    check("eval_rule.read_only",
          ctx.writes == 0 and ctx.rules_modified is False
          and (root / "games/xiangqi/game.json").read_text(encoding="utf-8") == before,
          (ctx.writes, ctx.rules_modified))

    # (8) 黑白棋夹具：合法落点 4（用 eval_rule 直接查 def 返回值）
    root2 = _mk_selftest_root(othello_game())
    b2 = Build("v4g-eval-rule-oth", root2)
    ctx2 = ToolContext(b2, "xiangqi")

    def call2(args: dict):
        txt = asyncio.run(dispatch(ctx2, "eval_rule", args))
        try:
            return json.loads(txt)
        except Exception:
            return {"raw": txt}

    ro = call2({"expr": {"legal_place": {"side": "red"}}})
    check("eval_rule.othello_legal4",
          ro.get("ok") is True and sorted(map(tuple, ro.get("value") or []))
          == [(2, 4), (3, 5), (4, 2), (5, 3)], ro)

    # (9) 复现 LIVE-007 C2 根因：翻转谓词写成「ray 含起点 + 同方判据」→ 恒空 []
    gp = root2 / "games/xiangqi/game.json"
    gdata = json.loads(gp.read_text(encoding="utf-8"))
    gdata["defs"]["buggy_legal"] = {
        "params": ["s"],
        "doc": "C2 错误写法复现：ray 含起点 → take_while 第一项就是空格 → 恒空",
        "body": {"filter": [{"region": "board"}, {"let": {"bind": {
            "run": {"take_while": [
                {"ray": [{"var": "it"}, [1, 0], 8, True]},
                {"let": {"bind": {"p": {"piece_at": {"var": "it"}}},
                         "in": {"if": [{"var": "p"},
                                       {"==": [{"var": "p.side"}, {"var": "s"}]}, False]}}}]},
            "end": {"index": [{"var": "run"}, {"len": {"var": "run"}}]},
        }, "in": {"and": [{">=": [{"len": {"var": "run"}}, 1]},
                           {"!=": [{"var": "end"}, None]}]}}}]},
    }
    gp.write_text(json.dumps(gdata, ensure_ascii=False, indent=2), encoding="utf-8")
    rb = call2({"expr": {"len": {"buggy_legal": {"s": "red"}}}})
    rb2 = call2({"expr": {"buggy_legal": {"s": "red"}}})
    check("eval_rule.reproduces_empty_legal_predicate",
          rb.get("ok") is True and rb.get("value") == 0
          and rb2.get("ok") is True and rb2.get("value") == [], (rb, rb2))


# ── 工具摩擦点：place_targets 分区 + 含点 def 名的 patch 路径（ENG-P0-026）──
def t_rules_section_and_dotted_paths():
    import asyncio
    from agent.workspace import Build
    from agent.tools import ToolContext, dispatch, _rule_path_parts

    # (1) get_rules_section 认 place_targets 分区（顶层存在时直接读出）
    g_top = othello_game()
    g_top["place_targets"] = g_top["pieces"]["disc"].pop("place_targets")
    root = _mk_selftest_root(g_top)
    b = Build("v4g-sections", root)
    ctx = ToolContext(b, "xiangqi")
    r1 = asyncio.run(dispatch(ctx, "get_rules_section", {"section": "place_targets"}))
    check("section.place_targets_top_readable",
          r1.startswith("分区 place_targets") and "legal_place" in r1, r1[:160])

    # (2) 顶层没有 place_targets（只有棋子级）→ 不再报「未知语义分区」，
    #     而是指到 pieces.<type>.place_targets
    g_pc = othello_game()
    root2 = _mk_selftest_root(g_pc)
    b2 = Build("v4g-sections-2", root2)
    ctx2 = ToolContext(b2, "xiangqi")
    r2 = asyncio.run(dispatch(ctx2, "get_rules_section", {"section": "place_targets"}))
    check("section.place_targets_piece_level_hint",
          "未知语义分区" not in r2 and "pieces.disc.place_targets" in r2
          and "没有顶层 'place_targets'" in r2, r2[:240])

    # (3) patch_rules 能定位含点的 def 名：defs.beast.den_of → 键 "beast.den_of"
    g_dot = othello_game()
    g_dot["defs"]["beast"] = {"params": [], "doc": "干扰项（同名前缀）", "body": 1}
    g_dot["defs"]["beast.den_of"] = {"params": [], "doc": "含点键", "body": [[0, 0]]}
    root3 = _mk_selftest_root(g_dot)
    b3 = Build("v4g-sections-3", root3)
    ctx3 = ToolContext(b3, "xiangqi")
    r3 = asyncio.run(dispatch(ctx3, "patch_rules", {
        "path": "defs.beast.den_of", "value": {"params": [], "doc": "改过", "body": [[1, 1]]}}))
    data3 = json.loads((root3 / "games/xiangqi/game.json").read_text(encoding="utf-8"))
    check("patch.dotted_def_longest_prefix",
          r3.startswith("OK") and data3["defs"]["beast.den_of"]["body"] == [[1, 1]]
          and data3["defs"]["beast"]["body"] == 1,
          (r3[:80], data3["defs"].get("beast.den_of")))

    # (4) 嵌套路径：defs.beast.den_of.body → 先吃最长键 beast.den_of 再进其 body
    r4 = asyncio.run(dispatch(ctx3, "patch_rules", {
        "path": "defs.beast.den_of.body", "value": [[2, 2]]}))
    data4 = json.loads((root3 / "games/xiangqi/game.json").read_text(encoding="utf-8"))
    check("patch.dotted_def_nested",
          r4.startswith("OK") and data4["defs"]["beast.den_of"]["body"] == [[2, 2]],
          (r4[:80], data4["defs"].get("beast.den_of")))

    # (5) 引号段写法：defs."beast.den_of".doc
    r5 = asyncio.run(dispatch(ctx3, "patch_rules", {
        "path": 'defs."beast.den_of".doc', "value": "引号段改过"}))
    data5 = json.loads((root3 / "games/xiangqi/game.json").read_text(encoding="utf-8"))
    check("patch.quoted_segment",
          r5.startswith("OK") and data5["defs"]["beast.den_of"]["doc"] == "引号段改过",
          (r5[:80], data5["defs"].get("beast.den_of")))

    # (6) 数组下标 + 普通嵌套路径回归（旧行为不变）
    r6 = asyncio.run(dispatch(ctx3, "patch_rules", {
        "path": "goal.win.0.priority", "value": 7}))
    data6 = json.loads((root3 / "games/xiangqi/game.json").read_text(encoding="utf-8"))
    r7 = asyncio.run(dispatch(ctx3, "patch_rules", {
        "path": "pieces.disc.place_targets", "value": {"list": []}}))
    data7 = json.loads((root3 / "games/xiangqi/game.json").read_text(encoding="utf-8"))
    check("patch.legacy_array_and_piece_paths",
          r6.startswith("OK") and data6["goal"]["win"][0]["priority"] == 7
          and r7.startswith("OK") and data7["pieces"]["disc"]["place_targets"] == {"list": []},
          (r6[:60], r7[:60]))

    # (7) 首段非法 / 空段仍报错
    r8 = asyncio.run(dispatch(ctx3, "patch_rules", {"path": "defs2.x", "value": 1}))
    r9 = asyncio.run(dispatch(ctx3, "patch_rules", {"path": "defs..x", "value": 1}))
    r10 = asyncio.run(dispatch(ctx3, "patch_rules", {"path": "defs.", "value": 1}))
    check("patch.bad_section_and_empty_segment",
          r8.startswith("ERROR") and "首段必须是语义分区" in r8
          and r9.startswith("ERROR") and "空段" in r9
          and r10.startswith("ERROR") and "空段" in r10,
          (r8[:80], r9[:80], r10[:80]))

    # (8) 纯函数 _rule_path_parts 直测：最长前缀 / 引号 / 数组
    data = {"defs": {"a.b": {"body": 1}, "a": {"b": 2}},
            "goal": {"win": [{"id": "w"}]}}
    p1, e1 = _rule_path_parts(data, "defs.a.b")
    p2, e2 = _rule_path_parts(data, "defs.a")
    p3, e3 = _rule_path_parts(data, 'defs."a.b".body')
    p4, e4 = _rule_path_parts(data, "goal.win.0.id")
    check("path_parts.longest_prefix_and_quotes",
          e1 is None and p1 == ["defs", "a.b"]
          and e2 is None and p2 == ["defs", "a"]
          and e3 is None and p3 == ["defs", "a.b", "body"]
          and e4 is None and p4 == ["goal", "win", "0", "id"],
          (p1, p2, p3, p4, e1, e2, e3, e4))


def main() -> int:
    for fn in (t_gomoku, t_othello, t_doubeast, t_engine_generic,
               t_validation_gates, t_fast_path_gate, t_place_target_warning,
               t_place_collinear_warning, t_semantic_errors_explicit,
               t_place_moves_gate, t_eval_rule_tool,
               t_rules_section_and_dotted_paths):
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
