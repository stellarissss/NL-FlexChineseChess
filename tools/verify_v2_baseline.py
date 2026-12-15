#!/usr/bin/env python3
"""v2 基线（git c97d376 的 RuleEngine）↔ 当前 v4 SSOT（games/xiangqi/game.json）等价校验。

取代旧 `migrate_v2_to_v3.py --verify`（v3 schema 产物在 v4 下已不能编译；迁移映射只作历史存档）。
本脚本只读：HEAD 基线用 `git show` 取文本、v4 SSOT 直接读生产 game.json，不写任何文件。

校验口径（与 tools/test_v3_acceptance.py 的 A1 同一口径）：
  1) 开局 32 子：逐子 v2 `get_valid_moves` / `get_legal_moves` ↔ v4 棋子级落点 / legal_actions
  2) 随机 N 手对局：每手后逐子 valid 对照 + 双方 in_check / checkmate 对照 + 吃帅对照
输出 JSON：{"ok": bool, "pieces_compared": n, "diffs": [...], ...}

用法：python tools/verify_v2_baseline.py [--plies 24]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import migrate_v2_to_v3 as mig                                  # noqa: E402  （持有 v2 基线读取工具）
from core.compiler import load_game                             # noqa: E402
from core.lang.engine import RulesEngine                        # noqa: E402

PROD_GAME = ROOT / "games/xiangqi/game.json"


def canon(moves) -> list:
    return sorted(tuple(int(c) for c in m) for m in (moves or []))


def v4_valid(eng: RulesEngine, st: dict, piece: dict) -> list:
    """棋子级落点（不过 turn.legal 的将军禁手过滤）：与 v2 get_valid_moves 同口径。"""
    rt = eng._make_runtime(st)
    env = eng._root(rt, st, side=piece.get("side"), actor=piece.get("side"))
    return canon(eng._eval_moves(piece, rt.view, st, rt, env))


def v4_legal(eng: RulesEngine, st: dict, piece: dict) -> list:
    acts = eng.legal_actions(st, side=piece.get("side"))
    return canon([a.get("to") for a in acts if a.get("piece_id") == piece.get("id")])


def verify(plies: int = 24) -> Dict[str, Any]:
    cls, err = mig.load_head_rule_engine()
    if cls is None:
        return {"ok": False, "reason": err}
    head_board = mig.git_show_json(str(mig.HEAD_CONFIGS / "board.json"))
    head_red = mig.git_show_json(str(mig.HEAD_CONFIGS / "pieces_red.json"))
    head_black = mig.git_show_json(str(mig.HEAD_CONFIGS / "pieces_black.json"))
    head_rules = mig.git_show_json(str(mig.HEAD_CONFIGS / "rules.json"))
    if not (head_board and head_red and head_black and head_rules):
        return {"ok": False, "reason": f"无法从 {mig.BASELINE_REF} 读取 v2 configs"}
    v2 = cls(head_board, head_red, head_black, head_rules)

    game = load_game(PROD_GAME)
    from core.compiler import compile_game
    res = compile_game(game, "xiangqi")
    if not res.ok:
        return {"ok": False, "reason": "v4 SSOT 编译失败", "errors": res.errors}
    eng = RulesEngine({}, game=game, game_id="xiangqi")

    diffs: List[dict] = []
    compared = 0

    def compare_state(st: dict, tag: str) -> None:
        nonlocal compared
        for p in st["pieces"]:
            if p.get("is_alive") is False:
                continue
            compared += 1
            a, b = canon(v2.get_valid_moves(p, st)), v4_valid(eng, st, p)
            if a != b:
                diffs.append({"at": f"{tag}/{p['id']}.valid", "v2": a, "v4": b})
            a, b = canon(v2.get_legal_moves(p, st)), v4_legal(eng, st, p)
            if a != b:
                diffs.append({"at": f"{tag}/{p['id']}.legal", "v2": a, "v4": b})

    st = eng.new_state()
    opening_n = len(st["pieces"])
    compare_state(st, "opening")

    flags: Dict[str, Any] = {}

    def compare_flags(state: dict, tag: str) -> None:
        for side in ("red", "black"):
            a = (bool(v2.is_in_check(side, state)), bool(v2.is_checkmate(side, state)))
            b = (bool(eng.is_in_check(side, state)), bool(eng.is_checkmate(side, state)))
            flags[f"{tag}.{side}"] = {"v2": a, "v4": b}
            if a != b:
                diffs.append({"at": f"{tag}/{side}.flags", "v2": a, "v4": b})
        a, b = v2.is_general_captured(state), eng.is_general_captured(state)
        flags[f"{tag}.captured"] = {"v2": a, "v4": b}
        if a != b:
            diffs.append({"at": f"{tag}/captured", "v2": a, "v4": b})

    rnd = random.Random(7)
    st4 = eng.new_state()
    played = 0
    for i in range(int(plies)):
        side = st4.get("current_turn")
        acts = eng.legal_actions(st4, side=side)
        if not acts:
            break
        a = dict(rnd.choice(acts))
        a["side"] = side
        eng.apply_action(st4, a)
        played += 1
        compare_state(st4, f"ply{played}")
        compare_flags(st4, f"ply{played}")

    return {
        "ok": not diffs,
        "baseline_ref": mig.BASELINE_REF,
        "game_schema": game.get("_schema"),
        "opening_pieces": opening_n,
        "plies_played": played,
        "pieces_compared": compared,
        "diff_count": len(diffs),
        "diffs": diffs[:20],
        "flags": flags,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--plies", type=int, default=24, help="随机对局手数（默认 24）")
    args = ap.parse_args(argv)
    rep = verify(args.plies)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
