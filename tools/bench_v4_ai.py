#!/usr/bin/env python3
"""v4 AI 基准脚本（P1 验收）：连续 N 步记录每步耗时均值 / 峰值 / 节点数 / 深度。

用法：
  python tools/bench_v4_ai.py                # 象棋 easy/medium/hard × 10 步
  python tools/bench_v4_ai.py --plies 10 --fixtures   # 附带五子棋/黑白棋/斗兽棋

判据（用户要求）：每步 < 1s；智力不降（同一套评估/搜索，深度与节点数可对照）；
速度不随局面复杂度明显递增（对比同一局前期 vs 后期每步耗时）。
v3 基线（上一轮实测，同一台机器）：easy 66.5ms / medium 948.6ms / hard 12190.7ms。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.compiler import compile_game, load_game         # noqa: E402
from core.lang.engine import RulesEngine                  # noqa: E402

V3_BASELINE_MS = {"easy": 66.5, "medium": 948.6, "hard": 12190.7}
XL = ["games/xiangqi/game.json"]


def _stat(ms: List[float]) -> Dict[str, Any]:
    if not ms:
        return {"n": 0}
    return {"n": len(ms), "mean": round(statistics.mean(ms), 1),
            "median": round(statistics.median(ms), 1),
            "max": round(max(ms), 1), "min": round(min(ms), 1)}


def bench_game(game_path: Path, game_id: str, difficulty: str, plies: int) -> Dict[str, Any]:
    game = load_game(game_path)
    res = compile_game(game, game_id)
    if not res.ok:
        return {"ok": False, "errors": res.errors[:3]}
    eng = RulesEngine({}, game=game, game_id=game_id)
    eng.set_difficulty(difficulty)
    st = eng.new_state()
    searcher = eng._searcher_obj()
    times: List[float] = []
    nodes: List[int] = []
    depths: List[int] = []
    for _ in range(plies):
        if st["game_status"]["state"] != "playing":
            break
        side = st.get("current_turn")
        t0 = time.perf_counter()
        a = eng.ai_action(st, side)
        dt = (time.perf_counter() - t0) * 1000
        if not a:
            break
        times.append(dt)
        nodes.append(int(getattr(searcher, "last_nodes", 0) or 0))
        depths.append(int(getattr(searcher, "last_depth", 0) or 0))
        a = dict(a)
        a.setdefault("side", side)
        try:
            eng.apply_action(st, a)
        except Exception:
            break
    half = max(1, len(times) // 2)
    return {
        "ok": True, "game": game_id, "difficulty": difficulty,
        "moves": len(times),
        "ms": _stat(times),
        "first_half_mean": round(statistics.mean(times[:half]), 1) if times else 0,
        "second_half_mean": round(statistics.mean(times[half:]), 1) if times[half:] else 0,
        "nodes_mean": round(statistics.mean(nodes), 0) if nodes else 0,
        "nodes_max": max(nodes) if nodes else 0,
        "depth_max": max(depths) if depths else 0,
        "per_move_ms": [round(x, 1) for x in times],
        "status": st["game_status"].get("state"),
        "v3_baseline_ms": V3_BASELINE_MS.get(difficulty),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--plies", type=int, default=10, help="每个难度连续测多少步（默认 10）")
    ap.add_argument("--fixtures", action="store_true", help="附带通用夹具（五子棋/黑白棋/斗兽棋）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args(argv)

    rows: List[Dict[str, Any]] = []
    for diff in ("easy", "medium", "hard"):
        rows.append(bench_game(ROOT / XL[0], "xiangqi", diff, args.plies))
    if args.fixtures:
        from v4_fixtures import FIXTURES, gomoku_game
        # 额外覆盖 19×19 大分支落子类（QA-LIVE-002 C1b：该尺寸曾出现 >1s）
        fixtures = dict(FIXTURES)
        fixtures["gomoku19"] = lambda: gomoku_game(19)
        for name in fixtures:
            g = fixtures[name]()
            tmp = ROOT / "runtime" / f"_bench_{name}.json"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
            for diff in ("easy", "medium", "hard"):
                rows.append(bench_game(tmp, name, diff, args.plies))
            try:
                tmp.unlink()
            except Exception:
                pass

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print("=== v4 AI 基准（象棋）===")
        print(f"{'难度':8s} {'步数':>4s} {'均值ms':>8s} {'中位ms':>8s} {'峰值ms':>8s} "
              f"{'前半/后半':>14s} {'节点均值':>9s} {'深度':>4s} {'v3基线ms':>9s}")
        for r in rows:
            if not r.get("ok") or r.get("game") != "xiangqi":
                continue
            ms = r["ms"]
            print(f"{r['difficulty']:8s} {ms['n']:4d} {ms['mean']:8.1f} {ms['median']:8.1f} "
                  f"{ms['max']:8.1f} {str(r['first_half_mean']) + '/' + str(r['second_half_mean']):>14s} "
                  f"{r['nodes_mean']:9.0f} {r['depth_max']:4d} {str(r['v3_baseline_ms']):>9s}")
            print("         每步ms:", r["per_move_ms"])
        if args.fixtures:
            print("\n=== 通用夹具（同一引擎/搜索器）===")
            print(f"{'棋种':10s} {'难度':8s} {'步数':>4s} {'均值ms':>8s} {'峰值ms':>8s} "
                  f"{'节点均值':>9s} {'深度':>4s}")
            for r in rows:
                if not r.get("ok") or r.get("game") == "xiangqi":
                    continue
                ms = r["ms"]
                print(f"{r['game']:10s} {r['difficulty']:8s} {ms['n']:4d} {ms['mean']:8.1f} "
                      f"{ms['max']:8.1f} {r['nodes_mean']:9.0f} {r['depth_max']:4d}")
    over = [r for r in rows if r.get("ok") and r["ms"].get("max", 0) >= 1000]
    print(f"\n超过 1s 的项：{[(r['game'], r['difficulty'], r['ms']['max']) for r in over] or '无'}")
    return 1 if over else 0


if __name__ == "__main__":
    sys.exit(main())
