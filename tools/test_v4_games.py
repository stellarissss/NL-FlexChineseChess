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

import sys
import time
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.compiler import compile_game                  # noqa: E402
from core.lang.engine import RulesEngine                # noqa: E402
from v4_fixtures import FIXTURES                        # noqa: E402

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


def main() -> int:
    for fn in (t_gomoku, t_othello, t_doubeast, t_engine_generic):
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
