"""v4 通用规则引擎：全部行为由 CompiledRules（game.json 的表达式数据）驱动。

职责（不为任何棋种写分支）：
  · 局势构造        new_state        ← setup / turn.order / action_points
  · 合法动作        legal_actions    ← pieces[].moves / place_targets / turn.legal
  · 执行与轮转      apply_action     ← 走子 / 落子 / 吃子 / 行动点预算 / turn.skip / effects
  · 胜负            evaluate_goals   ← goal.win / goal.lose / goal.draw 的 when 表达式
  · 效果事件        run_effects      ← effects[].on / when / do
  · 求值根          表达式里看得见的 state / board / pieces / side / actor / opponent / game …

内核是「语言」：引擎只负责把这些表达式接进生命周期，不解释任何棋规概念。
"""
from __future__ import annotations

import copy
import time as _time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from core.engine import ActionError, GameEngine

from .compile import CompiledRules, compile_game, load_game
from .geometry import View
from .ops import OPS
from .runtime import BudgetExceeded, Env, Fn, Journal, LangError, Runtime

_MISSING = object()
# 搜索探针：单个胜负条件的预算（charge 数）与「太贵」阈值（秒）
_GOAL_PROBE_BUDGET = 1500
_GOAL_PROBE_MS = 0.0015


class SimState(dict):
    """simulate(action) 返回的只读投影：普通 dict + 自带的 view。"""
    pass


def _truthy(v) -> bool:
    if v is None or v is False:
        return False
    if isinstance(v, (list, tuple, dict, str)):
        return len(v) > 0
    return bool(v)


def _num(v, default=0):
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _iter_cells(res: Any) -> Iterable[Tuple[int, int]]:
    """把表达式返回的「落点列表」归一成 (x, y) 迭代（容忍 {to: [...]} 动作形状）。"""
    if not isinstance(res, (list, tuple)):
        return
    for c in res:
        if isinstance(c, dict):
            c = c.get("to")
        if isinstance(c, (list, tuple)) and len(c) == 2:
            try:
                yield (int(c[0]), int(c[1]))
            except (TypeError, ValueError):
                continue


class RulesEngine(GameEngine):
    id = "generic"
    name = "未命名棋局"
    interaction = "move"
    config_files: List[str] = []

    # ── 构造 ────────────────────────────────────────────────────────
    def __init__(self, configs: Optional[Dict[str, Any]] = None, *,
                 game: Optional[dict] = None, game_id: Optional[str] = None,
                 game_path: Optional[Any] = None):
        super().__init__(configs or {})
        if game is None:
            game = load_game(game_path) if game_path is not None else {}
        self.game: Dict[str, Any] = game if isinstance(game, dict) else {}
        self.game_id = game_id or self.id
        self.compilation = compile_game(self.game, self.game_id)
        if not self.compilation.ok:
            import json as _json
            raise ValueError("game.json 编译失败:\n" + _json.dumps(
                self.compilation.errors, ensure_ascii=False, indent=2))
        self.rules: CompiledRules = self.compilation.compiled
        self.compiled_rules = self.rules
        self.defs = self.rules.defs
        self.board = self.rules.board
        self.width = self.board.width
        self.height = self.board.height
        self.sides: List[str] = list(self.rules.sides or ["red", "black"])
        self.interaction = self.rules.interaction
        self.difficulty = str((self.rules.ai or {}).get("difficulty") or "medium")
        self._journal: Optional[Journal] = None
        self._effect_depth = 0
        self._board_ctx = self._build_board_ctx()
        self._game_ctx = self._build_game_ctx()
        self._searcher = None
        self._expensive_goals = set()   # 搜索探针里实测很贵的胜负条件（如「将死」要搜索）
        self.ai = self  # 兼容旧调用点（engine.ai.set_difficulty / engine.chess_ai）
        self.chess_ai = self

    # ── 静态上下文 ──────────────────────────────────────────────────
    def _build_board_ctx(self) -> Dict[str, Any]:
        regions: Dict[str, Any] = {}
        for name, reg in (self.board.regions or {}).items():
            if reg.by_side is not None:
                regions[name] = {s: [[x, y] for (x, y) in sorted(cells)]
                                 for s, cells in reg.by_side.items()}
            else:
                regions[name] = [[x, y] for (x, y) in sorted(reg.cells or ())]
        return {"width": self.width, "height": self.height, "regions": regions,
                "sides": list(self.sides), "river_line": self.board.river_line}

    def _build_game_ctx(self) -> Dict[str, Any]:
        meta = self.rules.meta or {}
        return {"id": self.game_id, "name": meta.get("name") or self.name,
                "sides": list(self.sides),
                "first": (self.rules.turn or {}).get("first") or (self.sides[0] if self.sides else None),
                "meta": meta}

    # ── 小工具 ──────────────────────────────────────────────────────
    def _other(self, side: Optional[str]) -> Optional[str]:
        if not self.sides:
            return None
        if side in self.sides:
            return self.sides[(self.sides.index(side) + 1) % len(self.sides)]
        return self.sides[0]

    def name_for(self, ptype: Any, side: Optional[str]) -> str:
        pdef = self.rules.pieces.get(ptype)
        return pdef.label(side) if pdef is not None else str(ptype or "")

    def _ended(self, state: Dict[str, Any]) -> bool:
        return (state.get("game_status") or {}).get("state") == "ended"

    def _turn_ctx(self, state: Dict[str, Any]) -> Dict[str, Any]:
        ts = state.get("turn_steps") if isinstance(state.get("turn_steps"), dict) else {}
        return {"number": state.get("turn_number", 0),
                "side": state.get("current_turn"),
                "allowed": ts.get("allowed", 0), "used": ts.get("used", 0)}

    def _make_runtime(self, state: Dict[str, Any], budget: Optional[int] = None,
                      journal: Optional[Journal] = None) -> Runtime:
        view = getattr(state, "view", None)
        if view is None:
            view = View(state, self.board)
        return Runtime(view, engine=self, board=self.board, sides=self.sides,
                       meta=self._game_ctx, budget=budget,
                       journal=self._journal if journal is None else journal)

    def _root(self, rt: Runtime, state: Dict[str, Any], side: Optional[str] = None,
              actor: Optional[str] = None, bind: Optional[dict] = None) -> Env:
        view = rt.view_for(state)
        if side is None:
            side = state.get("current_turn") or (self.sides[0] if self.sides else "red")
        root = {
            "state": state,
            "board": self._board_ctx,
            "side": side,
            "actor": actor if actor is not None else side,
            "opponent": self._other(side),
            "pieces": view.alive,
            "vars": state.get("variables") if isinstance(state.get("variables"), dict) else {},
            "turn": self._turn_ctx(state),
            "move_history": state.get("move_history") or [],
            "game": self._game_ctx,
        }
        if bind:
            root.update(bind)
        e = Env(root)
        e.rt = rt
        return e

    def _child(self, env: Env, bind: dict) -> Env:
        e = Env(dict(bind), env)
        e.rt = env.rt
        return e

    # ── 规则求值（供表达式 / 目标 / 工具调用）───────────────────────
    def _cell_ok(self, piece: dict, cell: Tuple[int, int], view: View) -> bool:
        x, y = cell
        if not (0 <= x < self.width and 0 <= y < self.height):
            return False
        target = view.piece_at(cell)
        if target is None:
            return True
        if target is piece:
            return False
        if target.get("side") == piece.get("side"):
            return False
        attrs = target.get("attrs") or {}
        if attrs.get("invulnerable") or attrs.get("eatable") is False:
            return False
        return True

    def _eval_moves(self, piece: dict, view: View, state: Dict[str, Any],
                    rt: Runtime, env: Env) -> List[List[int]]:
        """求值某枚棋子的 moves → 合法候选落点列表（几何 + 落点条件）。"""
        pdef = self.rules.pieces.get(piece.get("type"))
        if pdef is None or not pdef.moves:
            return []
        sub = self._child(env, {"self": piece, "side": piece.get("side")})
        out: List[List[int]] = []
        seen = set()
        for node in pdef.moves:
            res = node(sub)
            for cell in _iter_cells(res):
                if cell in seen:
                    continue
                if not self._cell_ok(piece, cell, view):
                    continue
                seen.add(cell)
                out.append([cell[0], cell[1]])
        return out

    def raw_targets(self, piece: dict, env: Env) -> List[List[int]]:
        """内核算子 legal_moves(piece) 的落地：按棋子类型的 moves 求值。"""
        rt = env.rt
        st = env.st if env.st is not None else rt.view.state
        view = rt.view if st is rt.view.state else rt.view_for(st)
        return self._eval_moves(piece, view, st, rt, env)

    # ── 行动点 ──────────────────────────────────────────────────────
    def _action_points(self, state: Dict[str, Any], side: str, rt: Optional[Runtime] = None) -> int:
        turn = self.rules.turn or {}
        node = turn.get("action_points_node")
        if node is None:
            return int(_num(turn.get("action_points"), 0))
        if rt is None:
            rt = self._make_runtime(state)
        try:
            val = node(self._root(rt, state, side=side, actor=side))
        except (LangError, BudgetExceeded):
            return 0
        return int(_num(val, 0))

    def _begin_turn(self, state: Dict[str, Any], side: str, rt: Runtime) -> None:
        allowed = self._action_points(state, side, rt)
        state["turn_steps"] = {"side": side, "allowed": allowed, "used": 0}

    def steps_remaining(self, state: Dict[str, Any], side: str) -> int:
        ts = state.get("turn_steps")
        if not isinstance(ts, dict) or ts.get("side") != side:
            return 0
        return max(0, int(ts.get("allowed", 0)) - int(ts.get("used", 0)))

    def actable_sides(self, state: Dict[str, Any]) -> List[str]:
        if self._ended(state):
            return []
        cur = state.get("current_turn")
        if not cur:
            return []
        if self.steps_remaining(state, cur) <= 0:
            return []
        return [cur]

    # ── 候选动作 ────────────────────────────────────────────────────
    def _place_types(self) -> List[str]:
        return [t for t, p in self.rules.pieces.items() if p.place]

    def _default_place_type(self) -> Optional[str]:
        for t in self._place_types():
            return t
        return None

    def _place_targets(self, state: Dict[str, Any], view: View, side: str,
                       ptype: Optional[str], rt: Runtime, env: Env) -> List[List[int]]:
        node = None
        pdef = self.rules.pieces.get(ptype) if ptype else None
        if pdef is not None and pdef.place_targets is not None:
            node = pdef.place_targets
        elif self.rules.place_targets is not None:
            node = self.rules.place_targets
        if node is not None:
            try:
                res = node(self._child(env, {"side": side, "piece_type": ptype}))
            except (LangError, BudgetExceeded):
                res = []
            cells = [(x, y) for (x, y) in _iter_cells(res)]
        else:
            cells = [(x, y) for x in range(self.width) for y in range(self.height)]
        out: List[List[int]] = []
        seen = set()
        for (x, y) in cells:
            if (x, y) in seen or not (0 <= x < self.width and 0 <= y < self.height):
                continue
            if view.piece_at((x, y)) is not None:
                continue
            seen.add((x, y))
            out.append([x, y])
        return out

    def _place_actions(self, state: Dict[str, Any], view: View, side: str,
                       rt: Runtime, env: Env, only_type: Optional[str] = None) -> List[dict]:
        if self.interaction != "place":
            return []
        types = [only_type] if only_type else self._place_types()
        out: List[dict] = []
        for ptype in types:
            pdef = self.rules.pieces.get(ptype)
            if pdef is None or not pdef.place:
                continue
            for cell in self._place_targets(state, view, side, ptype, rt, env):
                out.append({"type": "place", "to": cell, "side": side,
                            "piece_type": ptype, "name": self.name_for(ptype, side)})
        return out

    def _candidate_actions(self, state: Dict[str, Any], view: View, side: str,
                           rt: Runtime, env: Env, piece_id: Optional[str] = None) -> List[dict]:
        if self._ended(state):
            return []
        out: List[dict] = []
        for p in view.alive:
            if p.get("side") != side:
                continue
            if piece_id is not None and p.get("id") != piece_id:
                continue
            pdef = self.rules.pieces.get(p.get("type"))
            if pdef is None or not pdef.moves:
                continue
            sub = self._child(env, {"self": p, "side": side})
            seen = set()
            for node in pdef.moves:
                res = node(sub)
                for cell in _iter_cells(res):
                    if cell in seen:
                        continue
                    if not self._cell_ok(p, cell, view):
                        continue
                    seen.add(cell)
                    out.append({"type": "move", "piece_id": p.get("id"),
                                "to": [cell[0], cell[1]], "side": side})
        if piece_id is None:
            out.extend(self._place_actions(state, view, side, rt, env))
        return out

    def _filter_legal(self, state: Dict[str, Any], side: str, actions: List[dict],
                      rt: Optional[Runtime] = None) -> List[dict]:
        node = (self.rules.turn or {}).get("legal")
        if node is None or not actions:
            return actions
        if rt is None:
            rt = self._make_runtime(state)
        root = self._root(rt, state, side=side, actor=side)
        out: List[dict] = []
        for act in actions:
            env = self._child(root, {"action": act})
            try:
                if _truthy(node(env)):
                    out.append(act)
            except LangError:
                out.append(act)
        return out

    def candidate_actions(self, state: Dict[str, Any], side: Optional[str] = None,
                          piece_id: Optional[str] = None) -> List[dict]:
        side = side or state.get("current_turn")
        if not side or self._ended(state):
            return []
        rt = self._make_runtime(state)
        env = self._root(rt, state, side=side, actor=side)
        return self._candidate_actions(state, rt.view, side, rt, env, piece_id)

    def legal_actions(self, state: Dict[str, Any], piece_id: Optional[str] = None,
                      side: Optional[str] = None) -> List[dict]:
        cur = state.get("current_turn")
        side = side or cur
        if not side or self._ended(state):
            return []
        if not piece_id and side == cur and self.steps_remaining(state, side) <= 0:
            return []
        rt = self._make_runtime(state)
        env = self._root(rt, state, side=side, actor=side)
        acts = self._candidate_actions(state, rt.view, side, rt, env, piece_id)
        return self._filter_legal(state, side, acts, rt)

    # 内核算子入口（legal_actions(side) / candidate_actions(side) / can_act(side)）
    def legal_actions_env(self, side: Optional[str], env: Env) -> List[dict]:
        st = env.st if env.st is not None else env.rt.view.state
        return self.legal_actions(st, side=side)

    def candidate_actions_env(self, side: Optional[str], env: Env) -> List[dict]:
        st = env.st if env.st is not None else env.rt.view.state
        side = side or st.get("current_turn")
        if not side or self._ended(st):
            return []
        rt = env.rt
        view = rt.view if st is rt.view.state else rt.view_for(st)
        return self._candidate_actions(st, view, side, rt, env)

    def can_act_env(self, side: Optional[str], env: Env) -> bool:
        st = env.st if env.st is not None else env.rt.view.state
        side = side or st.get("current_turn")
        if not side or self._ended(st):
            return False
        if side == st.get("current_turn") and self.steps_remaining(st, side) <= 0:
            return False
        return bool(self.legal_actions_env(side, env))

    # ── 初始局面 ────────────────────────────────────────────────────
    def new_state(self) -> Dict[str, Any]:
        first = (self.rules.turn or {}).get("first") or (self.sides[0] if self.sides else "red")
        pieces = []
        for ip in self.rules.setup or ():
            ptype = ip.get("type")
            side = ip.get("side")
            pdef = self.rules.pieces.get(ptype)
            attrs = dict(pdef.attrs) if pdef is not None else {}
            attrs["value"] = pdef.value if pdef is not None else 1
            attrs.update(ip.get("_attrs_extra") or {})
            pieces.append({
                "id": ip.get("id"),
                "type": ptype,
                "name": ip.get("name") or self.name_for(ptype, side),
                "side": side,
                "position": list(ip.get("position") or [0, 0]),
                "is_alive": ip.get("is_alive", True),
                "custom_properties": dict(ip.get("custom_properties") or {}),
                "attrs": attrs,
            })
        state: Dict[str, Any] = {
            "board": {"width": self.width, "height": self.height},
            "pieces": pieces,
            "current_turn": first,
            "move_history": [],
            "game_status": {"state": "playing", "winner": None,
                            "win_condition": None, "custom_rules_active": []},
            "mechanisms": {"skip_turns": [], "ai_control": [], "random_moves": [],
                           "extra_turns": [], "move_limits": [], "player_control": []},
            "variables": dict(self.rules.setup_vars or {}),
            "turn_number": 1,
            "turn_steps": {"side": first, "allowed": 0, "used": 0},
        }
        rt = self._make_runtime(state)
        self._begin_turn(state, first, rt)
        self.run_effects("on_turn_start", rt, state,
                         {"side": first, "actor": first, "opponent": self._other(first)})
        return state

    # ── 执行动作 ────────────────────────────────────────────────────
    def _do_move(self, state: Dict[str, Any], view: View, action: dict,
                 journal: Optional[Journal], side: str) -> Optional[dict]:
        piece = view.piece_by_id(action.get("piece_id"))
        to_raw = action.get("to")
        if piece is None or not isinstance(to_raw, (list, tuple)) or len(to_raw) != 2:
            return None
        try:
            cell = (int(to_raw[0]), int(to_raw[1]))
        except (TypeError, ValueError):
            return None
        if not self._cell_ok(piece, cell, view):
            return None
        from_pos = list(piece.get("position") or [0, 0])
        target = view.piece_at(cell)
        if target is piece:
            return None
        if journal is not None:
            journal.piece(piece)
        piece["position"] = [cell[0], cell[1]]
        captured = None
        if target is not None:
            if journal is not None:
                journal.piece(target)
            target["is_alive"] = False
            captured = target
        entry = {"piece_id": piece.get("id"), "from": from_pos, "to": [cell[0], cell[1]],
                 "captured": captured.get("id") if captured is not None else None,
                 "side": side}
        state.setdefault("move_history", []).append(entry)
        view.rebuild()
        return {"type": "move", "piece": piece, "captured": captured, "from": from_pos,
                "to": [cell[0], cell[1]], "history": entry}

    def _do_place(self, state: Dict[str, Any], view: View, action: dict,
                  journal: Optional[Journal], side: str) -> Optional[dict]:
        to_raw = action.get("to")
        if not isinstance(to_raw, (list, tuple)) or len(to_raw) != 2:
            return None
        try:
            cell = (int(to_raw[0]), int(to_raw[1]))
        except (TypeError, ValueError):
            return None
        if not (0 <= cell[0] < self.width and 0 <= cell[1] < self.height):
            return None
        if view.piece_at(cell) is not None:
            return None
        ptype = action.get("piece_type") or self._default_place_type()
        pdef = self.rules.pieces.get(ptype)
        if pdef is None or not pdef.place:
            return None
        base = f"{side}_{ptype}_"
        n = sum(1 for p in state.get("pieces") or () if p.get("side") == side) + 1
        pid = action.get("id") or f"{base}{n}"
        while view.piece_by_id(pid) is not None:
            n += 1
            pid = f"{base}{n}"
        attrs = dict(pdef.attrs)
        attrs["value"] = pdef.value
        piece = {"id": pid, "type": ptype,
                 "name": action.get("name") or self.name_for(ptype, side),
                 "side": side, "position": [cell[0], cell[1]], "is_alive": True,
                 "custom_properties": {}, "attrs": attrs}
        if journal is not None:
            journal.spawn(state)
        state.setdefault("pieces", []).append(piece)
        entry = {"piece_id": pid, "from": None, "to": [cell[0], cell[1]],
                 "captured": None, "side": side}
        state.setdefault("move_history", []).append(entry)
        view.rebuild()
        return {"type": "place", "piece": piece, "captured": None, "from": None,
                "to": [cell[0], cell[1]], "history": entry}

    def _exec_action(self, state: Dict[str, Any], view: View, action: dict,
                     journal: Optional[Journal] = None, side: Optional[str] = None) -> Optional[dict]:
        atype = (action or {}).get("type") or "move"
        side = side or action.get("side") or state.get("current_turn")
        if atype == "place":
            return self._do_place(state, view, action, journal, side)
        if atype == "move":
            return self._do_move(state, view, action, journal, side)
        return None

    def _action_legal(self, state: Dict[str, Any], view: View, side: str, action: dict,
                      rt: Runtime, root: Env) -> bool:
        atype = (action or {}).get("type") or "move"
        if atype == "move":
            piece = view.piece_by_id(action.get("piece_id"))
            if piece is None or piece.get("side") != side:
                return False
            to_raw = action.get("to")
            if not isinstance(to_raw, (list, tuple)) or len(to_raw) != 2:
                return False
            try:
                cell = (int(to_raw[0]), int(to_raw[1]))
            except (TypeError, ValueError):
                return False
            targets = self._eval_moves(piece, view, state, rt, root)
            if [cell[0], cell[1]] not in targets:
                return False
        elif atype == "place":
            if self.interaction != "place":
                return False
            to_raw = action.get("to")
            if not isinstance(to_raw, (list, tuple)) or len(to_raw) != 2:
                return False
            try:
                cell = (int(to_raw[0]), int(to_raw[1]))
            except (TypeError, ValueError):
                return False
            ptype = action.get("piece_type") or self._default_place_type()
            pdef = self.rules.pieces.get(ptype)
            if pdef is None or not pdef.place:
                return False
            if [cell[0], cell[1]] not in self._place_targets(state, view, side, ptype, rt, root):
                return False
        elif atype == "pass":
            pass
        else:
            return False
        node = (self.rules.turn or {}).get("legal")
        if node is not None:
            try:
                if not _truthy(node(self._child(root, {"action": action}))):
                    return False
            except (LangError, BudgetExceeded):
                pass
        return True

    def apply_action(self, state: Dict[str, Any], action: Dict[str, Any]) -> Dict[str, Any]:
        if self._ended(state):
            raise ActionError("游戏已结束")
        if not isinstance(action, dict):
            raise ActionError("动作格式非法")
        cur = state.get("current_turn")
        side = action.get("side") or cur
        if side != cur:
            raise ActionError("不是该方回合")
        if self.steps_remaining(state, side) <= 0:
            raise ActionError("本回合行动步数已用尽")
        atype = action.get("type") or "move"
        rt = self._make_runtime(state)
        view = rt.view
        root = self._root(rt, state, side=side, actor=side)
        info = None
        if atype != "pass":
            if not self._action_legal(state, view, side, action, rt, root):
                raise ActionError("非法落点" if atype == "place" else "非法移动")
            info = self._exec_action(state, view, action, self._journal, side)
            if info is None:
                raise ActionError("动作执行失败")
            self._after_move_effects(state, view, info, side, rt)
        outcome = self.evaluate_goals(state, actor=side, rt=rt)
        if outcome:
            self._end(state, outcome)
            return state
        self._advance(state, side, rt)
        return state

    def _action_record(self, info: dict, side: str) -> dict:
        """把一次已执行动作整理成「与 legal_actions 输出同形」的动作记录。

        供 effects 的 when/do 通过 `action` 读本次动作（type/to/from/side/piece_id…）。
        字段与 candidate_actions/_place_actions 的动作一致（type/to/side/piece_id/
        piece_type/name），另补 from / piece / captured（取自执行信息，见 _do_move /
        _do_place 的返回与 move_history 条目）。
        """
        piece = info.get("piece") if isinstance(info.get("piece"), dict) else None
        captured = info.get("captured")
        act = {
            "type": info.get("type") or "move",
            "side": side,
            "piece": piece,
            "piece_id": piece.get("id") if piece is not None else None,
            "from": info.get("from"),
            "to": info.get("to"),
            # 与 move_history 条目一致：captured 存被吃子的 id（无吃子为 null）
            "captured": captured.get("id") if isinstance(captured, dict) else captured,
        }
        if piece is not None:
            act["piece_type"] = piece.get("type")
            act["name"] = piece.get("name")
        return act

    def _after_move_effects(self, state: Dict[str, Any], view: View, info: dict,
                            side: str, rt: Runtime) -> None:
        if not self.rules.effects:
            return
        atype = info.get("type")
        if atype == "place":
            events = ("on_place", "on_move")
        else:
            events = (("on_capture",) if info.get("captured") is not None else ()) + ("on_move",)
        before = {p.get("id"): p.get("side") for p in view.alive}
        bind = {"side": side, "actor": side, "opponent": self._other(side),
                "self": info.get("piece"), "dest": info.get("to"),
                "from": info.get("from"), "captured": info.get("captured"),
                # 本次动作记录：on_place / on_move / on_capture 同一形状，when/do 可读
                # action.to / action.type / action.from / action.captured / action.side …；
                # 回合类事件（on_turn_start 等）没有动作，不绑 action。
                "action": self._action_record(info, side)}
        for ev in events:
            self.run_effects(ev, rt, state, bind)
        flipped = []
        for p in state.get("pieces") or ():
            if not p.get("is_alive", True):
                continue
            old = before.get(p.get("id"), _MISSING)
            if old is _MISSING:
                continue
            if old != p.get("side"):
                flipped.append(p.get("id"))
        if flipped and isinstance(info.get("history"), dict):
            info["history"]["flipped"] = flipped

    def run_effects(self, event: str, rt: Runtime, state: Dict[str, Any],
                    bind: Optional[dict] = None) -> None:
        effs = self.rules.effects or ()
        if not effs or self._effect_depth >= 16:
            return
        side = (bind or {}).get("side") or state.get("current_turn")
        actor = (bind or {}).get("actor") or side
        self._effect_depth += 1
        try:
            root = None
            for eff in effs:
                if eff.get("on") != event:
                    continue
                if root is None:
                    root = self._root(rt, state, side=side, actor=actor, bind=bind)
                env = self._child(root, {})
                when = eff.get("when")
                if when is not None:
                    try:
                        if not _truthy(when(env)):
                            continue
                    except LangError:
                        continue
                for node in eff.get("do") or ():
                    node(env)
        finally:
            self._effect_depth -= 1

    def _advance(self, state: Dict[str, Any], side: str, rt: Runtime, *,
                 probe: bool = True) -> None:
        """消耗行动点 → 必要时换手 → 回合开始事件。

        probe=False 供 AI 搜索用：跳过末尾的「再判胜负 + 无着可走判负」探测。
        搜索器自己会在子节点判这两件事（否则每层多算一次全量走法生成）。
        正式对局（apply_action）永远用 probe=True，语义不变。
        """
        ts = state.get("turn_steps")
        if not isinstance(ts, dict) or ts.get("side") != side:
            ts = {"side": side, "allowed": 0, "used": 0}
            state["turn_steps"] = ts
        ts["used"] = int(ts.get("used", 0)) + 1
        if ts["used"] < int(ts.get("allowed", 0)):
            return
        self.run_effects("on_turn_end", rt, state,
                         {"side": side, "actor": side, "opponent": self._other(side)})
        nxt = self._other(side)
        state["turn_number"] = int(state.get("turn_number") or 0) + 1
        skip_node = (self.rules.turn or {}).get("skip")
        guard = 0
        while skip_node is not None and nxt is not None and guard < 8:
            try:
                env = self._root(rt, state, side=nxt, actor=nxt)
                skip = _truthy(skip_node(env))
            except LangError:
                skip = False
            if not skip:
                break
            state.setdefault("move_history", []).append(
                {"piece_id": None, "from": None, "to": None, "captured": None,
                 "note": f"{nxt} 的回合被跳过", "side": nxt})
            self.run_effects("on_turn_skip", rt, state,
                             {"side": nxt, "actor": nxt, "opponent": self._other(nxt)})
            nxt = self._other(nxt)
            guard += 1
        state["current_turn"] = nxt
        self._begin_turn(state, nxt, rt)
        self.run_effects("on_turn_start", rt, state,
                         {"side": nxt, "actor": nxt, "opponent": self._other(nxt)})
        if not probe:
            return
        # 回合开始效果可能改变局面（生成/移除/变量）：再判一次胜负
        outcome = self.evaluate_goals(state, actor=side, rt=rt)
        if outcome:
            self._end(state, outcome)
            return
        # 通用兜底：新回合方没有任何合法动作（且没有 goal 声明这种情况）→ 判负
        if nxt and self.steps_remaining(state, nxt) > 0:
            if not self.legal_actions(state, side=nxt):
                self._end(state, {"winner": side, "win_condition": "no_legal_moves",
                                  "section": "win", "goal_id": "no_legal_moves"})

    def _end(self, state: Dict[str, Any], outcome: dict) -> None:
        state["game_status"] = {
            "state": "ended",
            "winner": outcome.get("winner"),
            "win_condition": outcome.get("win_condition"),
            "custom_rules_active": (state.get("game_status") or {}).get("custom_rules_active", []),
        }

    # ── 胜负判定 ────────────────────────────────────────────────────
    def _goal_side(self, for_spec: Any, actor: Optional[str]) -> Optional[str]:
        sides = self.sides
        if for_spec in (None, "$side", "$self", "$actor"):
            return actor
        if for_spec == "$opponent":
            return self._other(actor)
        if for_spec == "$any":
            return actor
        if for_spec in sides:
            return for_spec
        return actor

    def evaluate_goals(self, state: Dict[str, Any], actor: Optional[str] = None,
                       rt: Optional[Runtime] = None, probe: bool = False) -> Optional[dict]:
        """判胜负：按 section（win→lose→draw）、priority 升序求值 goal.when。

        probe=True 是 AI 搜索专用口径（正式对局永远 probe=False，语义不变）：
          · 某些胜负条件自己就要搜索（象棋的「将死」= 对方无安全着法），逐节点
            求值会把搜索拖慢一个数量级；探针里实测「一次超过 GOAL_PROBE_MS」的
            条件会被记进 _expensive_goals，之后探针跳过它（搜索会深一层用更便宜的
            条件/吃子看到同样的结果，与 v3 AI 的口径一致）。
          · 每个条件给独立预算与独立 runtime：一个贵条件耗尽预算，不会连累后面的
            便宜条件（如「吃掉将帅」）。
        """
        if actor is None:
            actor = state.get("current_turn")
        if rt is None:
            rt = self._make_runtime(state)
        goal = self.rules.goal or {}
        expensive = self._expensive_goals
        for section in ("win", "lose", "draw"):
            entries = goal.get(section) or []
            if not entries:
                continue
            for g in sorted(entries, key=lambda e: e.get("priority", 99)):
                for_side = self._goal_side(g.get("for"), actor)
                if for_side is None:
                    continue
                key = (section, g.get("id"))
                if probe:
                    if key in expensive:
                        continue
                    t0 = _time.perf_counter()
                    old_budget = rt.budget
                    rt.budget = _GOAL_PROBE_BUDGET
                    try:
                        env = self._root(rt, state, side=for_side, actor=actor)
                        hit = _truthy(g["when"](env))
                    except (LangError, BudgetExceeded):
                        hit = False
                    finally:
                        rt.budget = old_budget
                    if _time.perf_counter() - t0 > _GOAL_PROBE_MS:
                        expensive.add(key)
                else:
                    try:
                        env = self._root(rt, state, side=for_side, actor=actor)
                        hit = _truthy(g["when"](env))
                    except (LangError, BudgetExceeded):
                        hit = False
                if not hit:
                    continue
                if section == "win":
                    return {"winner": for_side, "win_condition": g["id"],
                            "section": "win", "goal_id": g["id"]}
                if section == "lose":
                    return {"winner": self._other(for_side), "win_condition": g["id"],
                            "section": "lose", "goal_id": g["id"]}
                return {"winner": None, "win_condition": g["id"],
                        "section": "draw", "goal_id": g["id"]}
        return None

    # ── 模拟（纯读）──────────────────────────────────────────────────
    def simulate_eval(self, state: Dict[str, Any], view: View, action: dict, fn: Fn):
        """把 action 的棋盘效果就地施加 → 在影子绑定下求值 expr → 回滚。

        用撤销日志代替深拷贝：32 枚棋子的象棋局面也从 ~40µs 降到 ~3µs。
        """
        journal = Journal()
        mark = journal.mark()
        hist = state.get("move_history")
        hist_len = len(hist) if isinstance(hist, list) else 0
        for key in ("game_status", "current_turn", "turn_number", "turn_steps"):
            journal.scalar(state, key)
        prev = self._journal
        self._journal = journal
        try:
            self._exec_action(state, view, action, journal,
                              side=action.get("side") or state.get("current_turn"))
            view.rebuild()
            bind = {
                "state": state,
                "pieces": view.alive,
                "vars": state.get("variables") if isinstance(state.get("variables"), dict) else {},
                "turn": self._turn_ctx(state),
                "move_history": state.get("move_history") or [],
            }
            return fn.call(bind)
        finally:
            self._journal = prev
            journal.rollback(mark)
            if isinstance(hist, list) and len(hist) > hist_len:
                del hist[hist_len:]
            view.rebuild()

    def simulate_state(self, state: Dict[str, Any], view: View, action: dict) -> "SimState":
        """不带 expr 的 simulate：返回一个独立的状态投影（带自己的 view）。"""
        sim = SimState(copy.deepcopy(state))
        sim_view = View(sim, self.board)
        self._exec_action(sim, sim_view, action, None,
                          side=action.get("side") or state.get("current_turn"))
        sim.view = sim_view
        return sim

    # ── 供数据层调用的具名定义（如 in_check / checkmate / stalemate）────
    def call_def(self, name: str, args: Sequence[Any] = (), state: Optional[Dict[str, Any]] = None,
                 side: Optional[str] = None, actor: Optional[str] = None,
                 budget: Optional[int] = None) -> Any:
        spec = self.rules.defs.get(name)
        if spec is None or spec.body is None:
            return None
        if state is None:
            state = {}
        rt = self._make_runtime(state, budget=budget)
        env = self._root(rt, state, side=side, actor=actor)
        e2 = Env({p: a for p, a in zip(spec.params, args)}, env)
        e2.rt = rt
        return spec.body(e2)

    def is_in_check(self, side: str, state: Dict[str, Any]) -> bool:
        if "in_check" not in self.rules.defs:
            return False
        try:
            return bool(_truthy(self.call_def("in_check", [side], state, side=side, actor=side)))
        except (LangError, BudgetExceeded):
            return False

    def is_checkmate(self, side: str, state: Dict[str, Any]) -> bool:
        if "checkmate" not in self.rules.defs:
            return False
        try:
            return bool(_truthy(self.call_def("checkmate", [side], state, side=side, actor=side)))
        except (LangError, BudgetExceeded):
            return False

    def is_stalemate(self, side: str, state: Dict[str, Any]) -> bool:
        if "stalemate" not in self.rules.defs:
            return False
        try:
            return bool(_truthy(self.call_def("stalemate", [side], state, side=side, actor=side)))
        except (LangError, BudgetExceeded):
            return False

    def is_general_captured(self, state: Dict[str, Any]) -> Optional[str]:
        if "side_alive" not in self.rules.defs:
            return None
        for side in self.sides:
            try:
                alive = _truthy(self.call_def("side_alive", [side], state, side=side, actor=side,
                                              budget=2000))
            except (LangError, BudgetExceeded):
                alive = True
            if not alive:
                return self._other(side)
        return None

    # ── AI ──────────────────────────────────────────────────────────
    @property
    def rule_engine(self):
        """兼容旧调用点（/api/check_status 取 is_in_check(side, state)）。"""
        return self

    def set_difficulty(self, level: str) -> None:
        if level:
            self.difficulty = str(level)

    def _searcher_obj(self):
        if self._searcher is None:
            from .search import Searcher
            self._searcher = Searcher(self)
        return self._searcher

    def ai_action(self, state: Dict[str, Any], side: str) -> Optional[dict]:
        if self.steps_remaining(state, side) <= 0:
            raise ActionError("本回合行动步数已用尽，AI 不应手")
        return self._searcher_obj().best_action(state, side)

    def _human_side(self) -> str:
        ai = self.rules.ai or {}
        hs = ai.get("human_side")
        if hs in self.sides:
            return str(hs)
        if self.interaction == "place":
            return self.sides[0] if self.sides else "red"
        return "red" if "red" in self.sides else (self.sides[0] if self.sides else "red")

    def should_ai_move(self, state: Dict[str, Any], side: str) -> bool:
        return side != self._human_side()

    def is_player_controlled(self, state: Dict[str, Any], side: str) -> bool:
        return side == self._human_side()

    # ── 杂项契约 ────────────────────────────────────────────────────
    def status(self, state: Dict[str, Any]) -> Dict[str, Any]:
        return state.get("game_status") or {"state": "playing", "winner": None}

    def tick(self, state: Dict[str, Any], now: Optional[float] = None) -> bool:
        return False

    def capabilities(self) -> Dict[str, Any]:
        return {"randomness": "state", "async_actions": False, "realtime": None}

    def mechanisms_summary(self, state: Dict[str, Any]) -> List[str]:
        out: List[str] = []
        variables = state.get("variables")
        if isinstance(variables, dict):
            for k, v in variables.items():
                if v not in (0, None, False, "", []):
                    out.append(f"{k}={v}")
        return out

    def meta(self) -> Dict[str, Any]:
        meta = self.rules.meta or {}
        return {
            "id": self.id,
            "name": meta.get("name") or self.name,
            "interaction": self.interaction,
            "width": self.width,
            "height": self.height,
            "sides": list(self.sides),
            "human_side": self._human_side(),
            "first_side": (self.rules.turn or {}).get("first") or self.sides[0],
            "schema": self.rules.schema,
            "source_hash": self.rules.source_hash,
        }

    # ── 前端配置（configs/* 的真相源仍是 game.json，这里按需派生）──────
    def export_configs(self) -> Dict[str, Any]:
        """把 CompiledRules 派生为前端正在读的 configs 形状（board/pieces_*/rules）。

        前端 static/app.js 读的是 configs.board.geometry / appearance、pieces_* 的
        label/is_king、rules 的胜法说明 —— 它们必须跟着 game.json 的改动走，
        否则「规则改了、画面没改」。这里只派生「能派生」的字段，ui_config 不动。
        """
        board_sec = (self.rules.sections or {}).get("board") or {}
        palace = {}
        reg = self.board.regions.get("palace")
        if reg is not None and reg.by_side:
            for side, cells in reg.by_side.items():
                if cells:
                    xs = [c[0] for c in cells]
                    ys = [c[1] for c in cells]
                    palace[side] = {"top_left": [min(xs), min(ys)],
                                    "bottom_right": [max(xs), max(ys)]}
        geometry = {"width": self.width, "height": self.height,
                    "river_line": self.board.river_line}
        if palace:
            geometry["palace"] = palace
        appearance = board_sec.get("appearance") if isinstance(board_sec.get("appearance"), dict) else {}
        out: Dict[str, Any] = {"board": {"geometry": geometry, "appearance": appearance}}
        # V420 §3：声明式棋盘拓扑/视觉是一等原语，从 game.json.board 全量透传。
        # 前端 renderTopology() 读 configs.board.topology / visual；二者不参与编译，
        # 故直接取原始 game.json（SSOT），深拷贝避免派生链反向污染源文件。
        game_board = (self.game or {}).get("board") if isinstance(self.game, dict) else {}
        for key in ("topology", "visual"):
            val = game_board.get(key) if isinstance(game_board, dict) else None
            if val is not None:
                out["board"][key] = copy.deepcopy(val)
        for side in self.sides:
            pieces = {}
            for ptype, pdef in self.rules.pieces.items():
                entry: Dict[str, Any] = {"label": pdef.label(side)}
                if pdef.attrs.get("is_king"):
                    entry["is_king"] = True
                pieces[ptype] = entry
            out[f"pieces_{side}"] = {"side": side, "pieces": pieces, "custom_pieces": []}
        wins = [{"id": g["id"], "display": g.get("display") or g["id"],
                 "priority": g.get("priority", 99)} for g in (self.rules.goal or {}).get("win") or []]
        out["rules"] = {
            "win_conditions": {w["id"]: {"enabled": True, "display_name": w["display"],
                                         "priority": w["priority"]}
                               for w in wins},
            "special_rules": {},
            "turn_rules": {"turn_order": "alternating",
                           "first_player": (self.rules.turn or {}).get("first")},
            "ai_difficulty": {"current": self.difficulty,
                              "levels": (self.rules.ai or {}).get("levels") or {},
                              "personality": (self.rules.ai or {}).get("personality") or {}},
            "human_side": (self.rules.ai or {}).get("human_side"),
        }
        return out
