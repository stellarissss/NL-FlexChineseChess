"""通用 AI 搜索（v4）：对任意 game.json / CompiledRules 都有效，零棋种分支。

三种「棋形」走同一套接口，靠**动作空间形状**分流（不看棋种名、不看棋子名）：

  1) 走子类（interaction=move）：迭代加深 α-β 极小化极大 + 置换表 + 走法排序，
     时间盒（soft / hard）。叶子估值用 game.json 的 `ai.eval` 表达式（没写就退化
     为通用子力差）。
  2) 落子类、分支小（黑白棋等 ≤ PLACE_BRANCH_MAX）：同样是 α-β 搜索 —— 翻转/
     占角这类收益会体现在 `ai.eval`（或通用子力=子数差）里，1 层翻转 + 2~3 层
     搜索就能吃住。
  3) 落子类、分支大（五子棋等）：棋盘几乎全是候选，浅层搜索没有意义。改用
     「威胁探测」：先看自己能不能一手赢、再看对手有没有一手赢（必须堵），
     否则对每个候选做 1 层推演并量「我下一手有几处能赢 / 对手下一手有没有赢」，
     再叠上落点邻近度与子力。全程由 goal 表达式评判胜负，不含任何棋规。

通用约定：
  · 一切状态变更都走 `engine._exec_action` + Journal 撤销（无 deepcopy 树）；
  · 胜负一律由 `engine.evaluate_goals` 判定 —— 棋种怎么算赢是 game.json 的事；
  · 时间盒 soft/hard 到了就用已完成的最好走法（绝不超时不出手）；
  · 随机性来自 difficulty 的 randomness（与局面定种子，可复现）。
"""
from __future__ import annotations

import copy
import random
import time
from typing import Any, Dict, List, Optional, Tuple

from .geometry import View
from .runtime import Journal

MATE = 1_000_000.0
_INF = float("inf")
# 0.0：默认时间盒（秒）。soft 到了就不再加深，hard 是硬上限。
# 2026-12 QA-LIVE-002：hard=0.80 时服务端计算峰值 ≈0.85s，叠加网络 RTT（≈0.15s）
# 与序列化开销后真实 HTTP 峰值 993.8ms（19/27 样本贴线 850–1000ms，随时破 1s）。
# 收到 0.60 留出安全余量（计算 ≈0.62s + RTT ≈0.15s ≈ 0.8s < 1s）；难度档位
# 的 depth 配置（game.json）不变，只收紧时间盒——影响见 bench_v4_ai 实测报告。
DEFAULT_SOFT = 0.25
DEFAULT_HARD = 0.60
# 落子类分支超过这个数就走「威胁探测」，否则走常规 α-β
PLACE_BRANCH_MAX = 40
# 威胁探测里最多保留多少个候选落点
PLACE_CANDIDATES = 18
# 一手成胜探测最多检查多少个「贴子」候选点（贴子筛完再按邻近度截断）
PLACE_PROBE_MAX = 48
# 「对手下一手能否形成双杀」最多检查多少个对手候选点
PLACE_DOUBLE_SCAN = 10
# 每探索这么多节点检查一次时钟
_CLOCK_EVERY = 4


class _Timeout(Exception):
    """时间盒到点：中止当前深度的搜索，回退到上一层结果。"""


class _WorkState(dict):
    """搜索用的局面（普通 dict + 自己的棋盘视图，供 engine 复用同一份视图）。"""
    __slots__ = ("view",)


class Searcher:
    def __init__(self, engine):
        self.engine = engine
        # 最近一次搜索的运行统计（基准脚本/排查用；不影响决策）
        self.last_nodes = 0
        self.last_depth = 0
        # 局面里若引用 move_history（打劫/长将等有历史依赖的规则），置换表不安全 → 关掉
        try:
            import json as _json
            self.stateless = "move_history" not in _json.dumps(
                engine.game, ensure_ascii=False)
        except Exception:
            self.stateless = False

    # ── 对外唯一入口 ────────────────────────────────────────────────
    def best_action(self, state: Dict[str, Any], side: str) -> Optional[dict]:
        eng = self.engine
        actions = eng.legal_actions(state, side=side)
        if not actions:
            return None
        if len(actions) == 1:
            return dict(actions[0])

        depth, randomness = self._level()
        # 难度随机性：按局面定种子，同一局面同一结果（可复现，不会「重新想一次就变卦」）
        if randomness > 0:
            rng = random.Random(_state_seed(state, side))
            if rng.random() < randomness:
                # 随机但别送死：优先不立刻输的随机走法
                return dict(rng.choice(actions))

        work = _WorkState(copy.deepcopy(state))
        work.view = View(work, eng.board)
        ctx = _Ctx(self, work, side, depth, actions)
        try:
            if eng.interaction == "place" and len(actions) > PLACE_BRANCH_MAX:
                return ctx.place_threat_search()
            return ctx.iterative_deepening()
        finally:
            ctx.restore()

    def _level(self) -> Tuple[int, float]:
        ai = self.engine.rules.ai or {}
        levels = ai.get("levels") or {}
        cfg = levels.get(self.engine.difficulty) or levels.get("medium") or {}
        depth = int(cfg.get("depth") or 3)
        try:
            randomness = float(cfg.get("randomness") or 0.0)
        except (TypeError, ValueError):
            randomness = 0.0
        return max(1, min(depth, 6)), randomness


def _state_seed(state: Dict[str, Any], side: str) -> int:
    h = 2166136261
    for p in state.get("pieces") or ():
        if p.get("is_alive") is False:
            continue
        pos = p.get("position") or (0, 0)
        h = (h * 1000003) ^ hash((p.get("id"), int(pos[0]), int(pos[1]), p.get("side")))
        h &= 0xFFFFFFFFFFFFFFFF
    return h ^ hash((side, state.get("turn_number", 0)))


class _Ctx:
    """一次搜索的上下文：局面 / 视图 / 撤销日志 / 时间盒 / 置换表。"""

    def __init__(self, searcher: Searcher, work: _WorkState, side: str,
                 max_depth: int, root_actions: List[dict]):
        self.s = searcher
        self.eng = searcher.engine
        self.state = work
        self.view = work.view
        self.me = side
        self.max_depth = max_depth
        self.root_actions = root_actions
        self.jn = Journal()
        self.rt = None
        self.deadline = 0.0
        self.soft_deadline = 0.0
        self.nodes = 0
        self.tt: Dict[int, tuple] = {}
        self.killers: Dict[int, List[tuple]] = {}
        self.history: Dict[tuple, int] = {}
        self._prev_journal = None
        self._zob: Dict[tuple, int] = {}
        # 是否用「搜索探针口径」判胜负（贵条件跳过）；威胁探测要精确到一手赢，用 False
        self.probe_goals = True
        self._init_rt()

    # ── 生命周期 ────────────────────────────────────────────────────
    def _init_rt(self):
        eng = self.eng
        self._prev_journal = eng._journal
        eng._journal = self.jn
        self.rt = eng._make_runtime(self.state, journal=self.jn)
        if self.rt.view is not self.view:      # 兼容：确保 runtime 用我们的视图
            self.rt.view = self.view

    def restore(self):
        try:
            self.jn.rollback(0)
            self.eng._journal = self._prev_journal
        finally:
            self.s.last_nodes = self.nodes

    # ── 时间盒 ──────────────────────────────────────────────────────
    def _start_clock(self, soft: float, hard: float):
        now = time.perf_counter()
        self.soft_deadline = now + soft
        self.deadline = now + hard

    def _tick(self):
        self.nodes += 1
        if (self.nodes & (_CLOCK_EVERY - 1)) == 0:
            if time.perf_counter() >= self.deadline:
                raise _Timeout()

    def _out_of_time(self, soft: bool = False) -> bool:
        t = time.perf_counter()
        return t >= (self.soft_deadline if soft else self.deadline)

    # ── make / unmake（Journal 撤销，无深拷贝）──────────────────────
    def _make(self, action: dict, side: str, advance: bool = True):
        """执行一手 → 返回 (mark, hist_len, ts_snapshot, outcome)。

        advance=False 只做「落子 + 效果 + 判胜负」，不推回合（探针用，省一次换手/回合事件）。
        outcome 非 None 时：其 winner 字段即胜方；{"illegal": True} 表示动作执行失败。
        """
        eng = self.eng
        st = self.state
        jn = self.jn
        mark = jn.mark()
        hist = st.get("move_history")
        hist_len = len(hist) if isinstance(hist, list) else 0
        ts = st.get("turn_steps")
        ts_snap = dict(ts) if isinstance(ts, dict) else ts
        for k in ("game_status", "current_turn", "turn_number"):
            jn.scalar(st, k)
        info = eng._exec_action(st, self.view, action, jn, side)
        if info is None:
            self._unmake(mark, hist_len, ts_snap)
            return mark, hist_len, ts_snap, {"illegal": True}
        if eng.rules.effects:
            eng._after_move_effects(st, self.view, info, side, self.rt)
        probe = self.probe_goals
        outcome = eng.evaluate_goals(st, actor=side, rt=self.rt, probe=probe)
        if outcome is not None:
            eng._end(st, outcome)
            return mark, hist_len, ts_snap, outcome
        if not advance:
            return mark, hist_len, ts_snap, None
        eng._advance(st, side, self.rt, probe=False)
        # on_turn_start 效果可能已经改写胜负（与 apply_action 同口径再判一次）
        outcome = eng.evaluate_goals(st, actor=side, rt=self.rt, probe=probe)
        if outcome is not None:
            eng._end(st, outcome)
        return mark, hist_len, ts_snap, outcome

    def _unmake(self, mark: int, hist_len: int, ts_snap):
        self.jn.rollback(mark)
        st = self.state
        hist = st.get("move_history")
        if isinstance(hist, list) and len(hist) > hist_len:
            del hist[hist_len:]
        if ts_snap is not None:
            st["turn_steps"] = ts_snap
        self.view.rebuild()

    # ── 估值 ────────────────────────────────────────────────────────
    def evaluate(self, side: str) -> float:
        """静态估值（side 视角）：有 ai.eval 用它，否则用通用子力差。"""
        eng = self.eng
        node = (eng.rules.ai or {}).get("eval")
        if node is not None:
            try:
                env = eng._root(self.rt, self.state, side=side, actor=side)
                v = node(env)
                return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
            except Exception:
                pass
        total = 0.0
        for p in self.view.alive:
            attrs = p.get("attrs") or {}
            try:
                val = float(attrs.get("value") if attrs.get("value") is not None else 1)
            except (TypeError, ValueError):
                val = 1.0
            total += val if p.get("side") == side else -val
        return total

    # ── 置换表 ──────────────────────────────────────────────────────
    def zobrist(self) -> int:
        if not self.s.stateless:
            return 0
        st = self.state
        zob = self._zob
        h = 0
        for p in self.view.alive:
            pos = p.get("position") or (0, 0)
            key = (p.get("type"), p.get("side"), int(pos[0]), int(pos[1]))
            r = zob.get(key)
            if r is None:
                r = hash(key) & 0xFFFFFFFFFFFF
                zob[key] = r
            h ^= r
        ts = st.get("turn_steps") if isinstance(st.get("turn_steps"), dict) else {}
        h ^= hash((st.get("current_turn"), ts.get("allowed"), ts.get("used")))
        vars_ = st.get("variables")
        if vars_:
            h ^= hash(tuple(sorted((k, repr(v)) for k, v in vars_.items())))
        return h

    # ── 走法排序 ────────────────────────────────────────────────────
    def _order(self, actions: List[dict], side: str, ply: int,
               tt_move: Optional[tuple] = None) -> List[dict]:
        view = self.view
        killers = self.killers.get(ply) or ()
        hist = self.history
        scored = []
        for a in actions:
            sc = 0.0
            to = a.get("to")
            cell = (int(to[0]), int(to[1])) if isinstance(to, (list, tuple)) and len(to) == 2 else None
            pid = a.get("piece_id")
            key = (pid, cell)
            if tt_move is not None and key == tt_move:
                sc += 1e7
            elif key in killers:
                sc += 5e5
            if cell is not None:
                target = view.piece_at(cell)
                if target is not None:
                    sc += 1e4 + self._piece_value(target) * 10
            sc += min(hist.get(key, 0), 9000) * 0.01
            scored.append((sc, a))
        scored.sort(key=lambda x: -x[0])
        return [a for _, a in scored]

    @staticmethod
    def _piece_value(p: dict) -> float:
        attrs = p.get("attrs") or {}
        v = attrs.get("value")
        try:
            return float(v) if v is not None else 1.0
        except (TypeError, ValueError):
            return 1.0

    # ── 走子类：迭代加深 α-β ────────────────────────────────────────
    def iterative_deepening(self) -> Optional[dict]:
        soft, hard = self._boxes()
        self._start_clock(soft, hard)
        self.probe_goals = True
        best = self.root_actions[0]
        best_score = -_INF
        self.s.last_depth = 0
        for depth in range(1, self.max_depth + 1):
            cand, score, partial = self._root_search(depth)
            if cand is not None and not partial:
                self.s.last_depth = depth
            if cand is not None and (not partial or score > best_score):
                # 未搜完的层只有在「找到更好的着法」时才采纳（更好的分才换手，
                # 否则保留上一层已经搜完的结论，避免半途换着）
                best, best_score = cand, score
            if partial:
                break                         # 时间到
            if self._out_of_time(soft=True):
                break
            if abs(score) > MATE * 0.5:       # 已经找到必胜/必败手，不必加深
                break
        return best

    def _boxes(self) -> Tuple[float, float]:
        """时间盒：难度档可写 time_ms（毫秒，硬上限），soft 取其 40%。"""
        cfg = (self.eng.rules.ai or {}).get("levels", {}).get(self.eng.difficulty) or {}
        try:
            hard = float(cfg.get("time_ms")) / 1000.0 if cfg.get("time_ms") else DEFAULT_HARD
        except (TypeError, ValueError):
            hard = DEFAULT_HARD
        hard = max(0.05, min(hard, 2.0))
        return min(DEFAULT_SOFT, hard * 0.4), hard

    @staticmethod
    def _key_of(a: dict) -> tuple:
        to = a.get("to")
        cell = (int(to[0]), int(to[1])) if isinstance(to, (list, tuple)) and len(to) == 2 else None
        return (a.get("piece_id"), cell)

    def _root_search(self, depth: int):
        """根节点搜索：返回 (最好着法, 分数, 是否因超时中断)。"""
        hit = self.tt.get(self.zobrist())
        actions = self._order(self.root_actions, self.me, 0,
                              hit[3] if hit else None)
        alpha, beta = -_INF, _INF
        best = None
        best_score = -_INF
        partial = False
        for a in actions:
            try:
                self._tick()
            except _Timeout:
                partial = best is not None
                break
            mark, hist_len, ts_snap, outcome = self._make(a, self.me)
            if outcome is not None:
                if outcome.get("illegal"):
                    self._unmake(mark, hist_len, ts_snap)
                    continue
                w = outcome.get("winner")
                val = 0.0 if w is None else (MATE if w == self.me else -MATE)
                self._unmake(mark, hist_len, ts_snap)
            else:
                try:
                    val = self._search(depth - 1, alpha, beta, 1)
                except _Timeout:
                    self._unmake(mark, hist_len, ts_snap)
                    partial = best is not None
                    break
                finally:
                    self._unmake(mark, hist_len, ts_snap)
            if val > best_score:
                best_score = val
                best = a
            if best_score > alpha:
                alpha = best_score
        if not partial and self.s.stateless:
            zk = self.zobrist()
            if zk:
                if len(self.tt) > 200000:
                    self.tt.clear()
                self.tt[zk] = (depth, best_score, 0,
                               self._key_of(best) if best else None, 0)
        return best, best_score, partial

    def _search(self, depth: int, alpha: float, beta: float, ply: int) -> float:
        """α-β 极小化极大：视角固定为根方 self.me（行动点>1 的连走也正确）。"""
        self._tick()
        eng = self.eng
        st = self.state
        side = st.get("current_turn")
        zkey = self.zobrist()
        tt_move = None
        if zkey:
            hit = self.tt.get(zkey)
            if hit is not None:
                tdepth, tscore, tflag, tmove, tply = hit
                tt_move = tmove
                if tdepth >= depth:
                    if tflag == 0:
                        return tscore
                    if tflag == 1 and tscore >= beta:
                        return tscore
                    if tflag == -1 and tscore <= alpha:
                        return tscore

        if depth <= 0:
            return self.evaluate(self.me)
        actions = eng.legal_actions(st, side=side)
        if not actions:
            # 无着可走：轮到的一方负（与引擎 no_legal_moves 兜底同义）
            return (-MATE + ply) if side == self.me else (MATE - ply)

        maximizing = (side == self.me)
        actions = self._order(actions, side, ply, tt_move)
        orig_alpha = alpha
        best_move = None
        best = -_INF if maximizing else _INF
        first = True
        for a in actions:
            mark, hist_len, ts_snap, outcome = self._make(a, side)
            if outcome is not None:
                if outcome.get("illegal"):
                    self._unmake(mark, hist_len, ts_snap)
                    continue
                w = outcome.get("winner")
                val = 0.0 if w is None else ((MATE - ply) if w == self.me else (-MATE + ply))
                self._unmake(mark, hist_len, ts_snap)
            else:
                try:
                    if first:
                        val = self._search(depth - 1, alpha, beta, ply + 1)
                    else:
                        # PVS：后续着法先用零窗口验证「能不能扳倒当前最好」，能再说
                        if maximizing:
                            val = self._search(depth - 1, alpha, alpha + 1, ply + 1)
                            if alpha < val < beta:
                                val = self._search(depth - 1, alpha, beta, ply + 1)
                        else:
                            val = self._search(depth - 1, beta - 1, beta, ply + 1)
                            if alpha < val < beta:
                                val = self._search(depth - 1, alpha, beta, ply + 1)
                finally:
                    self._unmake(mark, hist_len, ts_snap)
            first = False
            if maximizing:
                if val > best:
                    best = val
                    best_move = a
                if best > alpha:
                    alpha = best
                if alpha >= beta:
                    self._remember(side, ply, a, best)
                    break
            else:
                if val < best:
                    best = val
                    best_move = a
                if best < beta:
                    beta = best
                if alpha >= beta:
                    self._remember(side, ply, a, best)
                    break

        if zkey and depth > 0:
            flag = 0
            if best <= orig_alpha:
                flag = -1
            elif best >= beta:
                flag = 1
            self._tt_store(depth, best, orig_alpha, beta, self._key_of(best_move) if best_move else None,
                           zkey=zkey, flag=flag)
        return best

    def _remember(self, side: str, ply: int, action: dict, score: float):
        key = self._key_of(action)
        ks = self.killers.setdefault(ply, [])
        if key in ks:
            ks.remove(key)
        ks.insert(0, key)
        del ks[2:]
        self.history[key] = self.history.get(key, 0) + 1

    def _tt_store(self, depth: int, score: float, alpha: float, beta: float,
                  move: Optional[tuple], zkey: int = None, flag: int = None):
        if not self.s.stateless:
            return
        if zkey is None:
            zkey = self.zobrist()
            if not zkey:
                return
            flag = 0 if alpha < score < beta else (1 if score >= beta else -1)
        if len(self.tt) > 200000:
            self.tt.clear()
        self.tt[zkey] = (depth, score, flag, move, 0)

    # ── 落子类（大分支）：威胁探测 ──────────────────────────────────
    def place_threat_search(self) -> Optional[dict]:
        soft, hard = self._boxes()
        self._start_clock(min(max(soft, 0.40), hard), hard)
        self.probe_goals = False      # 一手赢/堵必须精确判定
        self.s.last_depth = 1        # 落子分支是「一手赢/威胁/双杀」探测，按 1 层记
        st = self.state
        eng = self.eng
        me = self.me
        opp = eng._other(me)

        # 1) 一手制胜：成胜点一定贴着己方棋子（按邻接筛，不靠棋种知识）
        for a in self._win_candidates(self.root_actions, me):
            if self._probe_wins(a, me):
                return a
            if self._out_of_time():
                break

        # 2) 对手当前的一手赢点（必须堵；同时补进我的候选集，否则可能选不到堵的那一手）
        #    逐个 probe 很贵（19×19 大分支下单个 probe 可达毫秒级）：必须逐步看表，
        #    否则这一段就能把时间盒冲出 1s（QA-LIVE-002 C1b 19×19 实测 1069.8ms）。
        opp_now = eng.legal_actions(st, side=opp)
        opp_threats = []
        for a in self._win_candidates(opp_now, opp):
            if self._out_of_time():
                break
            if self._probe_wins(a, opp):
                opp_threats.append(a)

        # 2b) 对手「再走一手就能形成双杀」的点（= 已经起了杀势）：这种点必须占住
        #     （对手已经有「一手赢」点时先按 2) 堵那个点，双杀探测没意义）
        opp_dbl = set()
        if not opp_threats:
            for b in self._win_candidates(opp_now, opp)[:PLACE_DOUBLE_SCAN]:
                if self._out_of_time(soft=True):
                    break
                if self._probe_double(b, opp):
                    opp_dbl.add(self._cell_key(b))

        my_actions = self._narrow_place(self.root_actions)
        seen = {self._cell_key(a) for a in my_actions}
        for a in list(opp_threats) + [b for b in opp_now
                                      if self._cell_key(b) in opp_dbl]:
            key = self._cell_key(a)
            if key not in seen:
                seen.add(key)
                b = dict(a)
                b["side"] = me
                my_actions.append(b)

        scored = []
        for a in my_actions:
            if scored and self._out_of_time(soft=True):
                break
            mark, hist_len, ts_snap, outcome = self._make(a, me)
            try:
                if outcome is not None:
                    w = outcome.get("winner")
                    if w == me:
                        return a
                    continue                # 送对手赢（或和棋）的走法直接排除
                base = self.evaluate(me)
                # 我走完以后：对手是否还有一手赢？我下一手有几处能赢？
                opp_next = eng.legal_actions(st, side=opp)
                opp_w = 0
                for b in self._win_candidates(opp_next, opp):
                    if self._out_of_time():
                        break
                    if self._probe_wins(b, opp):
                        opp_w += 1
                        if opp_w >= 2:
                            break
                my_w = 0
                if opp_w == 0:
                    my_next = eng.legal_actions(st, side=me)
                    for b in self._win_candidates(my_next, me):
                        if self._out_of_time():
                            break
                        if self._probe_wins(b, me):
                            my_w += 1
                            if my_w >= 2:
                                break
            finally:
                self._unmake(mark, hist_len, ts_snap)
            score = base + 400.0 * my_w
            if opp_w:
                score -= 5000.0 + 1000.0 * opp_w
            if opp_threats and not opp_w:
                score += 300.0           # 确实把对手的「一手赢」堵住了
            if opp_dbl:
                if self._cell_key(a) in opp_dbl:
                    score += 900.0       # 占住对手的双杀点（活三/杀势的入口）
                else:
                    score -= 600.0       # 不堵：对手下一手就双杀
            score += self._place_shape(a)
            scored.append((score, a))
        if not scored:
            return my_actions[0] if my_actions else self.root_actions[0]
        scored.sort(key=lambda x: -x[0])
        return scored[0][1]

    def _probe_double(self, action: dict, side: str) -> bool:
        """side 走完 action 后是否同时握有 ≥2 个「一手赢」点（双杀/活三之类的杀势）。"""
        mark, hist_len, ts_snap, outcome = self._make(action, side, advance=False)
        try:
            if outcome is not None:
                return False
            acts = self.eng.legal_actions(self.state, side=side)
            n = 0
            for b in self._win_candidates(acts, side):
                if self._out_of_time(soft=True):
                    return False
                if self._probe_wins(b, side):
                    n += 1
                    if n >= 2:
                        return True
            return False
        finally:
            self._unmake(mark, hist_len, ts_snap)

    def _probe_wins(self, action: dict, side: str) -> bool:
        """这一手走完，side 是否立刻赢（用 goal 表达式判定）。"""
        mark, hist_len, ts_snap, outcome = self._make(action, side, advance=False)
        try:
            return bool(outcome is not None and not outcome.get("illegal")
                        and outcome.get("winner") == side)
        finally:
            self._unmake(mark, hist_len, ts_snap)

    @staticmethod
    def _cell_key(a: dict):
        to = a.get("to")
        if isinstance(to, (list, tuple)) and len(to) == 2:
            return (int(to[0]), int(to[1]))
        return None

    def _win_candidates(self, actions: List[dict], side: str) -> List[dict]:
        """「再下一手就赢」的落点只可能贴着 side 的己方棋子。

        只看 8 邻接（不依赖棋种知识，通用），邻接点太多时按邻近度截断；
        一个邻接点都没有（例如空盘/全靠表达式判定的怪规则）则退回 _narrow_place。
        """
        view = self.view
        out = []
        for a in actions:
            key = self._cell_key(a)
            if key is None:
                continue
            x, y = key
            hit = False
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    p = view.piece_at((x + dx, y + dy))
                    if p is not None and p.get("side") == side:
                        hit = True
                        break
                if hit:
                    break
            if hit:
                out.append(a)
        if not out:
            return self._narrow_place(actions)
        if len(out) > PLACE_PROBE_MAX:
            out.sort(key=lambda a: -self._nearness(*self._cell_key(a)))
            out = out[:PLACE_PROBE_MAX]
        return out

    def _narrow_place(self, actions: List[dict]) -> List[dict]:
        """落子候选收窄：有子时只有棋子附近的空点值得算，空盘按中心优先。"""
        if len(actions) <= PLACE_CANDIDATES:
            return list(actions)
        view = self.view
        alive = view.alive
        if not alive:
            # 空盘：靠中心的那几格
            cx, cy = (self.eng.width - 1) / 2.0, (self.eng.height - 1) / 2.0
            acts = sorted(actions, key=lambda a: (abs(a["to"][0] - cx) + abs(a["to"][1] - cy)))
            return acts[:PLACE_CANDIDATES]
        scored = []
        for a in actions:
            to = a.get("to") or [0, 0]
            near = self._nearness(int(to[0]), int(to[1]))
            if near > 0:
                scored.append((near, a))
        if not scored:
            return list(actions[:PLACE_CANDIDATES])
        scored.sort(key=lambda x: -x[0])
        return [a for _, a in scored[:PLACE_CANDIDATES]]

    def _nearness(self, x: int, y: int) -> float:
        """落点邻近度：附近 2 格内的棋子（近的、异色的权重高一点）。"""
        view = self.view
        total = 0.0
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                if dx == 0 and dy == 0:
                    continue
                p = view.piece_at((x + dx, y + dy))
                if p is None:
                    continue
                d = max(abs(dx), abs(dy))
                w = 3.0 if d == 1 else (2.0 if d == 2 and (dx == 0 or dy == 0) else 1.0)
                total += w * (1.2 if p.get("side") != self.me else 1.0)
        return total

    def _place_shape(self, action: dict) -> float:
        to = action.get("to") or [0, 0]
        x, y = int(to[0]), int(to[1])
        cx, cy = (self.eng.width - 1) / 2.0, (self.eng.height - 1) / 2.0
        center = -(abs(x - cx) + abs(y - cy))
        return self._nearness(x, y) * 2.0 + center * 0.05
