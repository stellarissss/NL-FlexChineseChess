"""v3 原语解释器门面：引擎只依赖本类，不直接解析 game.json。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .context import Context
from .effects import EffectInterpreter
from .goal import GoalEvaluator
from .moves import MoveInterpreter
from .plugin_host import PluginExecutionError, PluginHost

_DIRECTION_VECTORS = {
    "h": [(1, 0)], "v": [(0, 1)],
    "diag1": [(1, 1)], "diag2": [(1, -1)],
}


class PrimitiveVM:
    """六大类原语 + 条件表达式 + $ref 的统一执行入口。"""

    def __init__(self, compiled: dict, plugin_dir: Any = None):
        self.compiled = compiled
        s = compiled.get("sections") or {}
        self.board: Dict[str, Any] = s.get("board") or {}
        self.moves_section: Dict[str, Any] = s.get("moves") or {}
        self.goal: Dict[str, Any] = s.get("goal") or {}
        self.turn: Dict[str, Any] = s.get("turn") or {}
        self.mechanisms: List[dict] = s.get("mechanisms") or []
        self.effects: List[dict] = s.get("effects") or []
        self.ai_config: Dict[str, Any] = s.get("ai") or {}

        self.width: int = int(self.board.get("width") or 9)
        self.height: int = int(self.board.get("height") or 10)
        # v2 geometry.river_line=5：红方 y<5 过河、黑方 y>=5 过河。
        # v3 river.between_rows=[4,5] 表示楚河汉界占据第 4/5 行，
        # 因此判过河的分界取上界 5（取下界会把 y=4 误判为未过河）。
        river_rows = (self.board.get("river") or {}).get("between_rows")
        self.river_line: int = int(river_rows[1] if river_rows and len(river_rows) > 1 else 5)
        self.regions: Dict[str, Any] = self.board.get("regions") or {}
        self.palaces: Dict[str, Any] = self.board.get("palaces") or {}
        self.move_defs: Dict[str, dict] = self.moves_section.get("pieces") or {}
        self.place_types: List[str] = list(self.moves_section.get("place_types") or [])
        self.interaction: str = self.moves_section.get("interaction") or "move"
        self.sides: List[str] = list(self.turn.get("order") or ["red", "black"])

        self.mech_flags: Dict[str, Any] = {}
        for m in self.mechanisms:
            params = m.get("params") or {}
            self.mech_flags[m.get("id") or m.get("kind")] = params.get("enabled", True)
            self.mech_flags[m.get("kind")] = params.get("enabled", True)

        self._self_check_guard = bool(self.mech_flags.get("mech.self_check_guard", False))
        self._flying_general_enabled = bool(self.mech_flags.get("mech.flying_general", True))
        self.king_types: Set[str] = {
            t for t, entry in self.move_defs.items()
            if (entry.get("attributes") or {}).get("is_king")
        } or {"general"}
        # 插件沙箱：注册门禁 + AST 白名单 + 超时熔断由 PluginHost 统一承担（§16.4）。
        # 构造失败不拖死引擎：记录受控错误，plugin_handlers 保持为空。
        self.plugin_handlers: Dict[str, Any] = {}
        self.plugin_errors: List[Dict[str, str]] = []
        try:
            self.plugin_host = PluginHost(compiled=compiled, plugin_dir=plugin_dir)
            self.plugin_handlers = self.plugin_host.handlers
            self.plugin_errors.extend(self.plugin_host.errors)
        except Exception as exc:  # pragma: no cover - 防御性，宿主内部已逐项捕获
            self.plugin_host = None
            self._record_plugin_error("<host>", "runtime",
                                      f"{type(exc).__name__}: {exc}")

        self.move = MoveInterpreter(self)
        self.goals = GoalEvaluator(self)
        self.effects_vm = EffectInterpreter(self)

    # ── 便捷访问 ───────────────────────────────────────────────────
    @property
    def self_check_guard(self) -> bool:
        return self._self_check_guard

    @property
    def flying_general(self) -> bool:
        return self._flying_general_enabled

    def other(self, side: Optional[str]) -> Optional[str]:
        if not self.sides:
            return None
        if side in self.sides:
            return self.sides[(self.sides.index(side) + 1) % len(self.sides)]
        return self.sides[0]

    def resolve(self, value: Any, ctx: Optional[Context] = None) -> Any:
        if isinstance(value, str) and value.startswith("$"):
            if value == "$self.type":
                return (ctx.piece or {}).get("type") if ctx else None
            if value == "$dest.type":
                target = self.piece_at(ctx.state, ctx.dest) if ctx and ctx.dest else None
                return (target or {}).get("type")
            return value
        return value

    def name_for_type(self, ptype: Any, side: Optional[str]) -> str:
        labels = (self.move_defs.get(ptype) or {}).get("labels") or {}
        return str(labels.get(side) or (next(iter(labels.values()), None) if labels else None) or ptype or "")

    def piece_at(self, state: Dict[str, Any], pos: Sequence[int]) -> Optional[dict]:
        return self.move.piece_at(state, pos)

    def _get_piece_at(self, pos, state):
        return self.move.piece_at(state, pos)

    def get_effective_modifier(self, piece: dict, attr: str, default: Any = None) -> Any:
        return self.move.resolve_modifiers(piece).get(attr, default)

    def _record_plugin_error(self, plugin_id: str, kind: str, detail: str) -> None:
        """受控错误落在运行错误台账，不向上抛、不拖死引擎（上限防内存增长）。"""
        if len(self.plugin_errors) < 100:
            self.plugin_errors.append(
                {"plugin": str(plugin_id), "kind": kind, "detail": str(detail)})

    def eval_plugin(self, plugin: Any, params: dict, ctx: Context) -> Any:
        """保持 goal.py:123 原签名；state 从 ctx 取，不新增调用点参数。"""
        name = plugin
        if isinstance(name, str) and name.startswith("plugin:"):
            name = name[len("plugin:"):]
        if not isinstance(name, str) or not name:
            self._record_plugin_error("<none>", "contract", "plugin 引用为空或类型非法")
            return False
        fn = self.plugin_handlers.get(name)
        if not callable(fn):
            self._record_plugin_error(name, "contract", "插件未注册或沙箱加载失败")
            return False
        try:
            # PluginHost 的 handler 已包好 schema 校验 + 超时熔断；state 取自 ctx。
            return fn(params, ctx.state, ctx)
        except PluginExecutionError as exc:
            self._record_plugin_error(name, exc.kind, exc.detail)
            return False
        except Exception as exc:
            self._record_plugin_error(name, "runtime",
                                      f"{type(exc).__name__}: {exc}")
            return False

    # ── 选择器 / 连续线 ────────────────────────────────────────────
    def find_consecutive_lines(self, state: Dict[str, Any], side: Optional[str],
                               length: int, directions: Optional[List[str]] = None,
                               of_type: Any = None) -> List[List[dict]]:
        if not side or length < 1:
            return []
        dirs: List[Tuple[int, int]] = []
        for name in (directions or ["h", "v", "diag1", "diag2"]):
            dirs.extend(_DIRECTION_VECTORS.get(name, []))
        pieces_by_cell = {}
        for p in state.get("pieces", []):
            if p.get("is_alive", True):
                pieces_by_cell[tuple(p["position"])] = p

        def owns(cell):
            p = pieces_by_cell.get(cell)
            if not p or p.get("side") != side:
                return False
            return of_type in (None, "$any") or p.get("type") == of_type

        lines: List[List[dict]] = []
        for dx, dy in dirs:
            for y in range(self.height):
                for x in range(self.width):
                    cell = (x, y)
                    if not owns(cell):
                        continue
                    prev = (x - dx, y - dy)
                    if owns(prev):
                        continue                    # 只在线头计数
                    seq = []
                    cx, cy = x, y
                    while owns((cx, cy)):
                        seq.append(pieces_by_cell[(cx, cy)])
                        cx += dx
                        cy += dy
                    if len(seq) >= length:
                        lines.append(seq[:max(length, 0)])
        return lines

    # ── 引擎兼容代理（保留 RuleEngine 的方法名，供 AI 复用）────────
    def get_valid_moves(self, piece: dict, state: dict) -> List[List[int]]:
        return self.move.get_valid_moves(piece, state)

    def get_legal_moves(self, piece: dict, state: dict) -> List[List[int]]:
        return self.move.get_legal_moves(piece, state)

    def is_in_check(self, side: str, state: dict) -> bool:
        return self.move.is_in_check(side, state)

    def is_checkmate(self, side: str, state: dict) -> bool:
        return self.move.is_checkmate(side, state)

    def is_stalemate(self, side: str, state: dict) -> bool:
        return self.move.is_stalemate(side, state)

    def is_general_captured(self, state: dict) -> Optional[str]:
        return self.move.general_captured(state)

    def resolve_modifiers(self, piece: dict) -> Dict[str, Any]:
        return self.move.resolve_modifiers(piece)

    def is_invulnerable(self, target: dict) -> bool:
        return self.move.is_invulnerable(target)

    # ── 运行态配置映射（供 MechanismEngineBase / ChessAI 消费）─────
    def runtime_rules(self) -> Dict[str, Any]:
        ap = self.turn.get("action_points") or {}
        ai = self.ai_config or {}
        rules: Dict[str, Any] = {
            "special_rules": {
                "self_check": {"enabled": self.self_check_guard},
                "flying_general": {"enabled": self.flying_general},
            },
            "ai_difficulty": {
                "current": ai.get("difficulty") or "medium",
                "levels": ai.get("levels") or {},
                "personality": ai.get("personality") or {},
            },
            "human_side": ai.get("human_side"),
            "moves_per_turn": ap.get("per_turn", 1),
        }
        rnd = ap.get("random")
        per = int(ap.get("per_turn", 1))
        if isinstance(rnd, dict):
            rules["random_steps"] = {
                "enabled": True,
                "min": int(rnd.get("min", 0)),
                "max": int(rnd.get("max", 3)),
                "sides": list(ap.get("sides") or self.sides),
            }
        elif per != 1:
            # 固定 N 步也走同一套行动点预算（N=1 时不启用，保持标准象棋零开销）
            rules["random_steps"] = {
                "enabled": True, "min": per, "max": per,
                "sides": list(self.sides),
            }
        return rules

    # ── 初始局面（完全来自 game.json.setup）───────────────────────
    def new_state_from_setup(self) -> Dict[str, Any]:
        pieces = []
        for ip in self.board.get("setup") or []:
            side, ptype = ip.get("side"), ip.get("type")
            pieces.append({
                "id": ip.get("id"),
                "type": ptype,
                "name": ip.get("name") or self.name_for_type(ptype, side),
                "side": side,
                "position": list(ip.get("position") or []),
                "is_alive": ip.get("is_alive", True),
                "custom_properties": dict(ip.get("custom_properties") or {}),
            })
        return {
            "board": {"width": self.width, "height": self.height},
            "pieces": pieces,
            "current_turn": self.turn.get("first") or (self.sides[0] if self.sides else "red"),
            "move_history": [],
            "game_status": {"state": "playing", "winner": None,
                            "win_condition": None, "custom_rules_active": []},
            "mechanisms": {"skip_turns": [], "ai_control": [], "random_moves": [],
                           "extra_turns": [], "move_limits": [], "player_control": []},
        }


__all__ = ["PrimitiveVM"]
