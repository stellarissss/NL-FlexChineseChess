"""象棋引擎（v3.0 · CompiledRules 驱动）。

与 v2 的行为契约逐项等价：将死 / 吃帅 / 困毙 / 飞将 / 送将禁手 /
0 步架空 / 行动点预算 / AI。差别只在"规则从哪来"：

  v2: configs/{board,rules,pieces_red,pieces_black,initial/...}.json
  v3: 单一 games/xiangqi/game.json → core.compiler.compile_game
      → CompiledRules → games/xiangqi/v3.PrimitiveVM → 本引擎

引擎不读取 configs 目录；旧文件是否存在与行为无关。
游戏要变（包括"象棋改五子棋"）只改 game.json，零改 Python。
"""
from __future__ import annotations

import copy
import json
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.engine import ActionError, GameEngine, state_rng
from core.compiler import compile_game, load_game
from ai import ChessAI
from mechanism_engine import MechanismEngineBase


def _import_v3():
    """按当前 engine.py 所在目录加载 v3 解释器（构建热替换时拿到新代码）。"""
    game_dir = str(Path(__file__).resolve().parent)
    inserted = game_dir not in sys.path
    if inserted:
        sys.path.insert(0, game_dir)
    # 解释器是 games/ 下的资产，load_engine 只清理裸名模块；这里主动防串构建
    for name in [n for n in tuple(sys.modules) if n == "v3" or n.startswith("v3.")]:
        sys.modules.pop(name, None)
    try:
        from v3 import Context, PrimitiveVM
    finally:
        if inserted:
            try:
                sys.path.remove(game_dir)
            except ValueError:
                pass
    return PrimitiveVM, Context


PrimitiveVM, Context = _import_v3()


class Engine(GameEngine):
    id = "xiangqi"
    name = "无限制象棋"
    interaction = "move"
    # v3：玩法规则不来自 configs；保留空列表以免上层按旧清单读死配置。
    config_files: List[str] = []

    def __init__(self, configs: Dict[str, Any]):
        super().__init__(configs or {})
        game_path = Path(__file__).resolve().parent / "game.json"
        self.game: Dict[str, Any] = load_game(game_path)
        self.compilation = compile_game(self.game, game_id=self.id)
        if not self.compilation.ok:
            raise ValueError("game.json 编译失败:\n" + json.dumps(
                self.compilation.errors, ensure_ascii=False, indent=2))
        self.compiled_rules: Dict[str, Any] = self.compilation.compiled
        self.vm: PrimitiveVM = PrimitiveVM(self.compiled_rules)
        self.interaction = self.vm.interaction
        # 兼容旧调用点：rule_engine 既是合法着法入口，也是 AI 的规则内核
        self.rule_engine = self.vm

        runtime = self.vm.runtime_rules()
        self.chess_ai = ChessAI(
            {}, {}, {}, runtime,
            (runtime.get("ai_difficulty") or {}).get("current", "medium"),
        )
        # ChessAI 内部持有的 RuleEngine 换成 v3 解释器：两边语义同源，
        # 不会出现"提示点按新规、AI 按旧规"的分歧。
        self.chess_ai.rule_engine = self.vm
        self.mech = MechanismEngineBase(runtime)
        self.mech.apply_personality_to_ai(self.chess_ai)

    # ── 初始局面 ───────────────────────────────────────────────────
    def new_state(self) -> Dict[str, Any]:
        # 旧 runtime / selftest 仍可能携带 initial_board_state；有则沿用，
        # 无则完全由 game.json.setup 构造。两条路径的棋子布局完全一致。
        init = self.configs.get("initial_board_state")
        if isinstance(init, dict) and init.get("pieces"):
            st = copy.deepcopy(init)
        else:
            st = self.vm.new_state_from_setup()
        st.setdefault("board", {})
        st["board"].setdefault("width", self.vm.width)
        st["board"].setdefault("height", self.vm.height)
        st.setdefault("mechanisms", {})
        st.setdefault("move_history", [])
        st.setdefault("game_status", {"state": "playing", "winner": None,
                                      "win_condition": None, "custom_rules_active": []})
        st.setdefault("current_turn", self.vm.turn.get("first")
                      or (self.vm.sides[0] if self.vm.sides else "red"))
        # 静态回合原语 → 运行态机制条目（动态 when 由 effect.apply_mech 驱动）
        mech = st.setdefault("mechanisms", {})
        for rule in self.vm.turn.get("rules") or []:
            kind, params = rule.get("kind"), (rule.get("params") or {})
            side = params.get("side") or st["current_turn"]
            if kind == "turn.extra":
                mech.setdefault("extra_turns", []).append({
                    "side": side, "remaining": params.get("count", 1),
                    "reason": "turn.extra",
                })
            elif kind == "turn.skip":
                mech.setdefault("skip_turns", []).append({
                    "side": side, "remaining": -1, "reason": "turn.skip",
                })
        # 开局掷骰不允许 0 步：否则 new_state() 的 current_turn 会被跳过，
        # 上层用它推断先手方就会错（保留 v2 语义）。
        self._begin_turn(st, st.get("current_turn", "red"), allow_zero=False)
        return st

    # ── 行动点预算 ─────────────────────────────────────────────────
    def steps_remaining(self, state: Dict[str, Any], side: str) -> int:
        if not self.mech:
            return 1
        return self.mech.steps_remaining(state, side)

    def actable_sides(self, state: Dict[str, Any]) -> List[str]:
        if (state.get("game_status") or {}).get("state") == "ended":
            return []
        cur = state.get("current_turn")
        if not cur:
            return []
        if self.mech and self.mech.random_steps_for_side(cur):
            if self.mech.steps_remaining(state, cur) <= 0:
                return []
        return [cur]

    def _begin_turn(self, state: Dict[str, Any], side: str,
                    allow_zero: bool = True) -> None:
        """唯一的回合开始事件：掷本回合行动点并处理 0 步架空。"""
        if not (self.mech and self.mech.random_steps_for_side(side)):
            return
        guard = 0
        while guard < 8:
            allowed = self.mech.roll_random_steps(state, side)
            if allowed > 0:
                return
            if not allow_zero:
                guard += 1
                continue
            state.setdefault("move_history", []).append({
                "piece_id": None, "from": None, "to": None, "captured": None,
                "note": f"{side} 本回合掷出 0 步，跳过",
            })
            side = self.vm.other(side) or side
            state["current_turn"] = side
            guard += 1
        # 连续 8 次掷 0 的兜底：强制给当前方 1 步，绝不留下无人可动的局面。
        state["turn_steps"] = {"side": side, "allowed": 1, "used": 0, "rolled": True}

    # ── 合法动作 ───────────────────────────────────────────────────
    def _is_place_piece(self, piece: dict) -> bool:
        defs = (self.vm.move_defs.get(piece.get("type")) or {}).get("moves") or []
        return any(m.get("kind") == "move.place_empty" for m in defs)

    def _place_type(self, side: Optional[str] = None) -> str:
        if self.vm.place_types:
            return self.vm.place_types[0]
        sides = self.vm.sides
        if side in sides and side in self.vm.move_defs:
            return side
        return next(iter(self.vm.move_defs), "stone")

    def legal_actions(self, state, piece_id=None, side=None) -> List[dict]:
        cur = state.get("current_turn")
        if cur and self.mech and self.mech.random_steps_for_side(cur):
            if self.mech.steps_remaining(state, cur) <= 0:
                return []
        out: List[dict] = []
        for p in state.get("pieces", []):
            if not p.get("is_alive", True):
                continue
            if piece_id and p["id"] != piece_id:
                continue
            if side and p.get("side") != side:
                continue
            if piece_id and p.get("side") != cur:
                continue
            if self._is_place_piece(p):
                continue                      # 放置类棋子走 place 动作，不走 move
            for pos in self.vm.get_legal_moves(p, state):
                out.append({"type": "move", "piece_id": p["id"], "to": list(pos)})

        if self.interaction == "place" and not piece_id:
            actor = side or cur
            ptype = self._place_type(actor)
            if actor and ptype:
                for pos in self.vm.move.place_empty_targets(state):
                    out.append({"type": "place", "to": list(pos), "side": actor,
                                "piece_type": ptype,
                                "name": self.vm.name_for_type(ptype, actor)})
        return out

    # ── 执行动作 ───────────────────────────────────────────────────
    def apply_action(self, state: Dict[str, Any], action: Dict[str, Any]) -> Dict[str, Any]:
        if state.get("game_status", {}).get("state") == "ended":
            raise ActionError("游戏已结束")

        side = action.get("side") or state.get("current_turn", "red")
        if side != state.get("current_turn"):
            raise ActionError("不是该方回合")

        if self.mech and self.mech.random_steps_for_side(side):
            if self.mech.steps_remaining(state, side) <= 0:
                raise ActionError("本回合行动步数已用尽")

        atype = action.get("type", "move")
        if atype == "place":
            self._apply_place(state, action, side)
            return state
        if atype != "move":
            raise ActionError("象棋只支持走子动作")

        pid = action.get("piece_id")
        to = list(action.get("to") or [])
        if not pid or len(to) != 2:
            raise ActionError("动作参数不完整")

        piece = next((p for p in state["pieces"] if p["id"] == pid and p.get("is_alive", True)), None)
        if not piece:
            raise ActionError("棋子不存在")
        if piece["side"] != side:
            raise ActionError("不是该方棋子")

        if to not in self.vm.get_legal_moves(piece, state):
            raise ActionError("非法移动")

        from_pos = list(piece["position"])
        target = self.vm.piece_at(state, to)
        piece["position"] = to
        if target and not self.vm.is_invulnerable(target):
            target["is_alive"] = False

        state.setdefault("move_history", []).append({
            "piece_id": piece["id"], "from": from_pos, "to": to,
            "captured": target["id"] if target else None,
        })

        ctx = Context(self.vm, state, piece=piece, dest=to, side=side,
                      actor=side, captured=target)
        if target:
            self.vm.effects_vm.run("effect.on_capture", state, ctx)
        self.vm.effects_vm.run("effect.on_move", state, ctx)

        # 吃帅立即终局（v2 apply_action 的落子后判定）——由 goal DSL 表达
        outcome = self.vm.goals.evaluate(state, side, only={"eliminate"}, include_draw=False)
        if outcome:
            self._end(state, outcome["winner"], outcome["win_condition"])
            return state

        self._advance_turn(state, side, ctx)
        return state

    def _apply_place(self, state: Dict[str, Any], action: Dict[str, Any],
                     side: str) -> None:
        if self.interaction != "place":
            raise ActionError("当前棋规不支持落子动作")
        to = list(action.get("to") or [])
        if len(to) != 2 or not (0 <= to[0] < self.vm.width and 0 <= to[1] < self.vm.height):
            raise ActionError("落子坐标不合法")
        if self.vm.piece_at(state, to):
            raise ActionError("目标格已被占用")
        ptype = action.get("piece_type") or self._place_type(side)
        if ptype not in self.vm.move_defs or not self._place_capable(ptype):
            raise ActionError("该棋子不支持落子")
        n = sum(1 for p in state.get("pieces", []) if p.get("side") == side) + 1
        piece = {
            "id": f"{side}_{ptype}_{n}", "type": ptype,
            "name": action.get("name") or self.vm.name_for_type(ptype, side),
            "side": side, "position": to, "is_alive": True, "custom_properties": {},
        }
        state.setdefault("pieces", []).append(piece)
        state.setdefault("move_history", []).append({
            "piece_id": piece["id"], "from": None, "to": to, "captured": None,
        })
        ctx = Context(self.vm, state, piece=piece, dest=to, side=side, actor=side)
        self.vm.effects_vm.run("effect.on_move", state, ctx)
        # 五子棋等落子类玩法的胜负：立刻按 goal DSL 判定。
        outcome = self.vm.goals.evaluate(state, side, include_draw=True)
        if outcome:
            self._end(state, outcome["winner"], outcome["win_condition"])
            return
        self._advance_turn(state, side, ctx)

    def _place_capable(self, ptype: str) -> bool:
        defs = (self.vm.move_defs.get(ptype) or {}).get("moves") or []
        return any(m.get("kind") == "move.place_empty" for m in defs)

    def _advance_turn(self, state, side, ctx=None):
        """走完一步后的回合结算：消耗一个行动点，点尽才换手。"""
        switch_turn = True
        if self.mech:
            state, info = self.mech.apply_post_move_mechanisms(state, side)
            switch_turn = info.get("switch_turn", True)

        # ① 消耗行动点；还有剩余则保持本方回合，不换手、不结算回合
        if self.mech and self.mech.random_steps_for_side(side):
            if self.mech.consume_step(state, side) > 0:
                return

        if not switch_turn:
            return

        # ② 行动点用尽：切换归属
        nxt = self.vm.other(side) or side
        state["current_turn"] = nxt
        state["turn_number"] = int(state.get("turn_number") or 0) + 1

        guard = 0
        while self.mech and self.mech.should_skip_turn(state, nxt) and guard < 4:
            state, _ = self.mech.apply_pre_turn_mechanisms(state, nxt)
            nxt = self.vm.other(nxt) or nxt
            state["current_turn"] = nxt
            guard += 1

        # ③ 唯一的回合开始事件：掷点数、处理 0 步架空
        self._begin_turn(state, nxt)

        self.vm.effects_vm.run("effect.on_turn_end", state, ctx or Context(self.vm, state, side=side, actor=side))
        self.vm.effects_vm.run("effect.on_turn_start", state,
                               Context(self.vm, state, side=state.get("current_turn"),
                                       actor=state.get("current_turn")))

        # ④ 将死/困毙判定必须用结算后的真实可行动方（_begin_turn 可能跳过它）
        cur = state.get("current_turn")
        if cur:
            actor = self.vm.other(cur)
            outcome = self.vm.goals.evaluate(state, actor, include_draw=True)
            if outcome:
                self._end(state, outcome["winner"], outcome["win_condition"])

    @staticmethod
    def _end(state, winner, reason):
        state["game_status"] = {
            "state": "ended",
            "winner": winner,
            "win_condition": reason,
            "custom_rules_active": (state.get("game_status") or {}).get("custom_rules_active", []),
        }

    # ── AI ────────────────────────────────────────────────────────
    def ai_action(self, state: Dict[str, Any], side: str) -> Optional[dict]:
        if self.mech and self.mech.steps_remaining(state, side) <= 0:
            raise ActionError("本回合行动步数已用尽，AI 不应手")

        if self.interaction == "place":
            moves = [a for a in self.legal_actions(state, side=side)
                     if isinstance(a, dict) and a.get("type") == "place"]
            if not moves:
                return None
            rng = state_rng(state, "place_ai")
            return dict(rng.choice(moves))

        if self.mech and self.mech.is_random_move_required(state, side):
            moves = []
            for p in state.get("pieces", []):
                if not p.get("is_alive", True) or p.get("side") != side:
                    continue
                for pos in self.vm.get_legal_moves(p, state):
                    moves.append({"type": "move", "piece_id": p["id"],
                                  "to": list(pos), "side": side})
            return random.choice(moves) if moves else None

        move = self.chess_ai.get_best_move(state)
        if not move:
            return None
        move = dict(move)
        move.setdefault("type", "move")
        move["side"] = side
        move.pop("from", None)
        return move

    def _human_side(self) -> str:
        hs = (self.vm.ai_config or {}).get("human_side")
        if hs in self.vm.sides:
            return hs
        interaction = getattr(self, "interaction", "move")
        if interaction == "place":
            return self.vm.sides[0] if self.vm.sides else "red"
        return "red" if "red" in self.vm.sides else (self.vm.sides[0] if self.vm.sides else "red")

    def should_ai_move(self, state: Dict[str, Any], side: str) -> bool:
        if not self.mech:
            return side != self._human_side()
        if self.mech.is_ai_controlled(state, side):
            return True
        return not self.mech.is_player_controlled(state, side)

    def is_player_controlled(self, state, side) -> bool:
        return bool(self.mech and self.mech.is_player_controlled(state, side))

    def mechanisms_summary(self, state) -> List[str]:
        return self.mech.get_active_mechanisms_summary(state) if self.mech else []

    def status(self, state: Dict[str, Any]) -> Dict[str, Any]:
        return state.get("game_status") or {"state": "playing", "winner": None}

    def tick(self, state: Dict[str, Any], now: Optional[float] = None) -> bool:
        return False                       # 标准象棋无实时机制

    def capabilities(self) -> Dict[str, Any]:
        return {"randomness": "state", "async_actions": False, "realtime": None}

    def meta(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "interaction": self.interaction,
            "width": self.vm.width,
            "height": self.vm.height,
            "sides": list(self.vm.sides),
        }
