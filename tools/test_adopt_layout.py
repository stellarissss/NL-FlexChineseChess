"""初始布局热并入（adopt_initial_layout）验证：改摆子不该把正在下的棋清掉。

跑法（服务器上）：
  cd /opt/chess-demo && CHESS_RUNTIME_DIR=/tmp/ctest-rt python tools/test_adopt_layout.py <build_id>
"""
import copy
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

build_id = sys.argv[1] if len(sys.argv) > 1 else ""
rt = Path(os.environ.get("CHESS_RUNTIME_DIR") or "/tmp/ctest-rt")
rt.mkdir(parents=True, exist_ok=True)
(rt / "active.json").write_text(json.dumps({"build": build_id, "game": "xiangqi", "ts": 0}))

from core.state import GameSession  # noqa: E402
from core.lang.engine import RulesEngine  # noqa: E402
from agent.workspace import Build    # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("  PASS " if cond else "  FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        fails.append(name)


s = GameSession()
s.reset()
eng = s.engine
st = s.state


def set_setup(init_pieces):
    """v4：模拟「新构建改了 game.json 的 setup 摆子」→ 换一个带新 setup 的引擎。"""
    game = copy.deepcopy(s.engine.game)
    game["setup"] = {"pieces": copy.deepcopy(init_pieces)}
    s.engine = RulesEngine({}, game=game, game_id="xiangqi")
    s._apply_derived_configs()
    return s.engine

# ── 1. 走成中局，并制造阵亡棋子 ──
for _ in range(30):
    side = st.get("current_turn")
    a = eng.ai_action(st, side)
    if not a:
        break
    a = dict(a)
    a.setdefault("side", side)
    try:
        eng.apply_action(st, a)
    except Exception:
        break
s.save()

dead_before = sorted(p["id"] for p in st["pieces"] if p.get("is_alive") is False)
alive_pos_before = {p["id"]: list(p["position"]) for p in st["pieces"] if p.get("is_alive") is not False}
print(f"中局：棋谱 {len(st.get('move_history') or [])} 步，阵亡 {len(dead_before)} 子 {dead_before}")

# ── 2. 模拟 Agent「再给我五个傻」：只往初始布局（game.json setup）里加 10 枚 ──
init = copy.deepcopy(s.engine.game["setup"]["pieces"])
# 测试卫生（偶发假失败修复）：随机对局里阵亡棋子可能正好躺在 setup 格上，
# 或新棋子被安排到阵亡格上 —— adopt 对「目标格被尸位占住」按「就近安置 / moved」
# 处理是**合法设计**（第 4 节专门验证它）。但那会让本节「既有棋子按新布局就位 /
# repositioned 计数一致」的断言随 AI 轨迹偶发失败（影响面与产品缺陷无关）。
# 所以这里先把压在 setup 格上的阵亡棋子挪到空位，再从「不含任何棋子/摆子」的
# 空格里选新棋子的摆子格，保证本节只考察「无占位冲突」的纯布局变更。
alive_xy = {(p["position"][0], p["position"][1])
            for p in st["pieces"] if p.get("is_alive") is not False}
setup_xy = {(p["position"][0], p["position"][1]) for p in init}
used_xy = set(alive_xy) | set(setup_xy)
for p in st["pieces"]:
    if p.get("is_alive") is False and p.get("position"):
        xy = (p["position"][0], p["position"][1])
        if xy in setup_xy:
            ny = next((x, y) for y in range(10) for x in range(9)
                      if (x, y) not in used_xy)
            p["position"] = [ny[0], ny[1]]
            used_xy.add(ny)
free = [(x, y) for y in range(10) for x in range(9) if (x, y) not in used_xy]
for i in range(5):
    init.append({"id": f"r_silly_{i+1}", "type": "soldier", "side": "red",
                 "position": list(free[i]), "name": "傻"})
    init.append({"id": f"b_silly_{i+1}", "type": "soldier", "side": "black",
                 "position": list(free[i + 5]), "name": "傻"})
set_setup(init)

res = s.adopt_initial_layout()
print("adopt:", res)
check("并入成功", res.get("ok") is True, str(res))
check("新增 10 枚", res.get("added") == 10, f"added={res.get('added')}")
check("未撤子", res.get("removed") == 0)
check("棋谱保留", len(s.state.get("move_history") or []) == len(st.get("move_history") or []))
check("回合保留", s.state.get("current_turn") == st.get("current_turn"))

pos_after = {p["id"]: list(p["position"]) for p in s.state["pieces"] if p.get("is_alive") is not False}
moved = [pid for pid, pos in alive_pos_before.items() if pos_after.get(pid) != pos]

# adopt 的设计语义是「按作弊语义搬子」：改摆子 = 让所有存活棋子按**新初始
# 布局**重新站位（core/state.py:hot_merge 的注释写得很明白 —— 摆子真变了才调
# adopt_initial_layout() 做摆子热并入，「按作弊语义更新存活棋子位置」）。
# 所以这里该断言的是「按新布局就位」，而不是「既有棋子位置一个没动」——
# 后者在任何一次真改摆子的发布上都必然失败（改摆子本来就要动棋子）。
expect_pos = {p["id"]: list(p["position"]) for p in init}
off_layout = [pid for pid, pos in pos_after.items() if expect_pos.get(pid) != pos]
check("既有棋子按新布局就位", not off_layout, str(off_layout[:5]))
# 且必须是「按布局差异逐个搬」：布局位置变了的棋子确实动了、没变的确实没动
expect_moved = {pid for pid, pos in alive_pos_before.items()
                if expect_pos.get(pid) is not None and expect_pos[pid] != pos}
check("搬子集合 = 布局差异集合", set(moved) == expect_moved,
      f"moved={sorted(moved)[:5]} expect={sorted(expect_moved)[:5]}")
check("repositioned 计数与搬子数一致", res.get("repositioned") == len(moved),
      f"repositioned={res.get('repositioned')} moved={len(moved)}")

dead_after = sorted(p["id"] for p in s.state["pieces"] if p.get("is_alive") is False)
check("阵亡的子没有被复活", dead_after == dead_before, f"{dead_before} -> {dead_after}")

alive_xy = [(p["position"][0], p["position"][1]) for p in s.state["pieces"] if p.get("is_alive") is not False]
check("没有两子叠在同一格", len(alive_xy) == len(set(alive_xy)))
check("棋子总数与开局一致", len(s.state["pieces"]) == len(init),
      f"{len(s.state['pieces'])} vs {len(init)}")

# ── 3. 从初始布局里撤掉 2 枚（AI 减子）：局中部该跟着减 ──
init2 = [p for p in init if p["id"] not in ("r_silly_1", "b_silly_1")]
set_setup(init2)
res2 = s.adopt_initial_layout()
print("adopt(减子):", res2)
check("减子并入成功", res2.get("ok") is True and res2.get("removed") == 2, str(res2))
check("减子后总数正确", len(s.state["pieces"]) == len(init2))

# ── 4. 新棋子落点被占：必须就近安置而不是叠上去 ──
# adopt 是「按新布局搬子」：阶段 A 会把**所有存活棋子**拉回新开局格，所以
# 能跟新棋子抢格的只剩**阵亡棋子躺着的格子**（death_spots，阶段 A 一开始
# 就并进 occupied 了）。这里把新棋子的开局格设在某个阵亡格上 —— 这就是
# v4 里真实会发生的占位冲突（Agent 加了枚子，它的开局格正好躺着具尸体）。
# 注：不能用「先走几手再并入」来造冲突 —— adopt 会把走动的棋子拉回去，
# 而且并入后的局面可能是终局（走不了子），那样测试会时灵时不灵。
init3 = copy.deepcopy(init2)
setup_xy = {(p["position"][0], p["position"][1]) for p in init3}
dead_now = [p for p in s.state["pieces"]
            if p.get("is_alive") is False and p.get("position")]
# 阵亡格必须落在 setup 之外：v4 编译器不允许 setup 内部重位（同格的两枚
# 开局棋子会被 E_SEMANTIC_INVALID 直接拦下），所以冲突只能来自「活局里
# 躺着一具尸体，而新棋子的开局格正好是它停的那格」。
dead_off = [p for p in dead_now
            if (p["position"][0], p["position"][1]) not in setup_xy]
if not dead_off:
    # 兜底（随机棋局的阵亡格可能恰好都在开局格上）：造一个同形的阵亡棋子
    alive_xy = {(p["position"][0], p["position"][1]) for p in s.state["pieces"]
                if p.get("is_alive") is not False}
    free_out = next((x, y) for y in range(10) for x in range(9)
                    if (x, y) not in setup_xy and (x, y) not in alive_xy)
    victim = next(p for p in s.state["pieces"] if p.get("is_alive") is not False)
    victim["is_alive"] = False
    victim["position"] = list(free_out)
    dead_off = [victim]
conflict_pos = list(dead_off[0]["position"])
print(f"冲突前置：新棋子开局格 {conflict_pos} 与阵亡棋子 {dead_off[0]['id']} 同格")
init3.append({"id": "r_silly_9", "type": "soldier", "side": "red",
              "position": list(conflict_pos), "name": "傻"})
set_setup(init3)
res3 = s.adopt_initial_layout()
print("adopt(占位冲突):", res3)
alive_xy = [(p["position"][0], p["position"][1]) for p in s.state["pieces"] if p.get("is_alive") is not False]
check("冲突时成功并入", res3.get("ok") is True, str(res3))
check("冲突时就近安置", res3.get("moved", 0) >= 1, f"moved={res3.get('moved')}")
check("冲突后仍无叠子", len(alive_xy) == len(set(alive_xy)))

# ── 5. 「改摆子」与「改规则」必须分开判定（v4：都写在 game.json 里）──
import json as _json
import tempfile
tmp_build = Path(tempfile.mkdtemp(prefix="adopt-v4-"))
base_game = _json.loads((ROOT / "games/xiangqi/game.json").read_text(encoding="utf-8"))
rel_gj = "games/xiangqi/game.json"
(tmp_build / "games/xiangqi").mkdir(parents=True)


def build_with(mutator):
    g = copy.deepcopy(base_game)
    mutator(g)
    (tmp_build / rel_gj).write_text(_json.dumps(g, ensure_ascii=False), encoding="utf-8")
    b = Build.__new__(Build)
    b.id = "tmp"
    b.root = tmp_build
    b.base_hashes = {}
    b.changed_files = lambda: [rel_gj]
    return b


for label, mutator, want_rules, want_layout in [
    ("只改摆子（setup 加子）",
     lambda g: g["setup"]["pieces"].append({"id": "r_silly_x", "type": "soldier",
                                            "side": "red", "position": [4, 4]}),
     True, True),
    ("只改规则（换胜法表达式）",
     lambda g: g["goal"]["win"][0].__setitem__("priority", 99), True, False),
    ("只改棋子定义（改 label）",
     lambda g: g["pieces"]["soldier"].__setitem__("labels", {"red": "兵兵", "black": "卒卒"}),
     True, False),
]:
    b = build_with(mutator)
    check(f"{label}：判定正确", b.touches_rules() is want_rules
          and b.touches_initial_layout() is want_layout,
          f"rules={b.touches_rules()} layout={b.touches_initial_layout()}")

# 改引擎文件（games/<id>/engine.py）仍算规则改动
b_py = Build.__new__(Build)
b_py.root = tmp_build
b_py.changed_files = lambda: ["games/xiangqi/engine.py"]
check("改引擎：判定正确", b_py.touches_rules() is True
      and b_py.touches_initial_layout() is False,
      f"rules={b_py.touches_rules()} layout={b_py.touches_initial_layout()}")

print("\n结果：", "全部通过" if not fails else f"{len(fails)} 项失败 -> {fails}")
sys.exit(1 if fails else 0)
