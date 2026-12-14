"""v3 原语字典 / Schema 常量（唯一真源）。

编译器与解释器共用这里的清单：任何新原语必须先入字典，否则编译期报错。
未知值一律报错，禁止静默忽略（延续 v2 对 sym 的设计纪律）。
"""
from __future__ import annotations

from typing import Dict, List, Tuple

SCHEMA_VERSION = "v3.0"

# ── 顶层 ──────────────────────────────────────────────────────────
TOP_REQUIRED: Tuple[str, ...] = (
    "_schema", "meta", "board", "pieces", "setup",
    "turn", "goal", "mechanisms", "effects", "ai",
)
TOP_OPTIONAL: Tuple[str, ...] = ("description", "plugins_registry", "plugins")

# ── 走法 ──────────────────────────────────────────────────────────
MOVE_PRIMITIVES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "move.jump": {
        "required": ("to",),
        "optional": ("block", "land", "sym", "when", "if", "then"),
    },
    "move.ray": {
        "required": ("dir",),
        "optional": ("max", "screens", "land", "sym", "when", "if", "then"),
    },
    "move.forward": {
        "required": ("steps",),
        "optional": ("when", "land"),
    },
    "move.pattern": {
        "required": ("offsets",),
        "optional": ("sym", "land", "when"),
    },
    "move.teleport": {
        "required": ("to_region",),
        "optional": ("land", "when"),
    },
    "move.place_empty": {
        "required": (),
        "optional": ("when", "region", "type"),
    },
}
# v2 写法 kind:"jump" / "ray" / "$forward" 的兼容别名
MOVE_KIND_ALIASES: Dict[str, str] = {
    "jump": "move.jump", "ray": "move.ray", "forward": "move.forward",
    "pattern": "move.pattern", "teleport": "move.teleport",
    "place_empty": "move.place_empty", "place": "move.place_empty",
}

# ── 对称 ──────────────────────────────────────────────────────────
SYMS: Tuple[str, ...] = (
    "none", "rotate4", "rotate4_mirror", "rotate8",
    "mirror_x", "mirror_y", "mirror",
)

# ── 条件 ──────────────────────────────────────────────────────────
CONDITION_PRIMITIVES: Dict[str, Tuple[str, ...]] = {
    "cond.in_region": ("pos", "region"),
    "cond.crossed_river": ("pos", "side"),
    "cond.same_side": ("pos", "side"),
    "cond.at_row": ("pos", "value", "row"),
    "cond.at_col": ("pos", "value", "col"),
    "cond.is_type": ("type",),
    "cond.is_alive": (),
    "cond.in_check": ("side",),
    "cond.count": ("select", "op", "value"),
    "cond.board_full": (),
    "cond.all": ("conditions",),
    "cond.any": ("conditions",),
    "cond.not": ("conditions",),
    "cond.custom": ("plugin",),
}
# v2 的裸键写法；编译器统一规范化为 cond.*
CONDITION_ALIASES: Dict[str, str] = {
    k[len("cond."):]: k for k in CONDITION_PRIMITIVES
}
LOGICAL_CONDS: Tuple[str, ...] = ("cond.all", "cond.any", "cond.not")
COUNT_OPS: Tuple[str, ...] = (">=", "<=", "==", "=", ">", "<")

# ── 目标 ──────────────────────────────────────────────────────────
GOAL_PATTERNS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "consecutive": {"required": ("length",), "optional": ("directions", "of_side", "of_type", "from", "select")},
    "occupied": {"required": ("region",), "optional": ("of_side", "select")},
    "eliminate": {"required": (), "optional": ("select", "of_side", "of_type", "type")},
    "checkmate": {"required": ("side",), "optional": ()},
    "stalemate": {"required": ("side",), "optional": ()},
    "reach_cell": {"required": ("region",), "optional": ("select", "of_side", "of_type")},
    "accumulate": {"required": ("var", "op", "value"), "optional": ()},
    "survive": {"required": ("turns",), "optional": ("side",)},
    "custom": {"required": ("plugin",), "optional": ()},
}
DIRECTIONS: Tuple[str, ...] = ("h", "v", "diag1", "diag2")

# ── 回合 ──────────────────────────────────────────────────────────
TURN_PRIMITIVES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "turn.alternating": {"required": (), "optional": ("order", "first")},
    "turn.action_points": {"required": (), "optional": ("per_turn", "random", "allow_zero", "sides")},
    "turn.extra": {"required": (), "optional": ("when", "count", "side")},
    "turn.skip": {"required": (), "optional": ("when", "side")},
    "turn.order_override": {"required": ("next",), "optional": ("when",)},
}

# ── 机制 ──────────────────────────────────────────────────────────
MECHANISM_PRIMITIVES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "mech.freeze": {"required": ("turns",), "optional": ("target", "side", "reason")},
    "mech.ai_takeover": {"required": ("side",), "optional": ("reason", "remaining")},
    "mech.random_steps": {"required": (), "optional": ("side", "sides", "distribution", "allow_zero", "reason")},
    "mech.move_limit": {"required": ("limit",), "optional": ("side", "scope", "remaining")},
    "mech.player_control": {"required": ("side",), "optional": ("player", "reason")},
    "mech.extra_turn": {"required": (), "optional": ("side", "when", "count", "remaining")},
    "mech.self_check_guard": {"required": (), "optional": ("enabled",)},
    "mech.flying_general": {"required": (), "optional": ("enabled",)},
    "mech.invulnerable": {"required": ("target",), "optional": ("duration",)},
    "mech.no_capture": {"required": ("target",), "optional": ("scope",)},
    "mech.custom": {"required": ("plugin",), "optional": ()},
}

# ── 效果 ──────────────────────────────────────────────────────────
EFFECT_EVENTS: Tuple[str, ...] = (
    "effect.on_capture", "effect.on_move", "effect.on_turn_start",
    "effect.on_turn_end", "effect.on_check", "effect.on_custom",
)
ACTION_PRIMITIVES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "action.spawn": {"required": ("type", "at"), "optional": ("side", "name")},
    "action.remove": {"required": ("target",), "optional": ()},
    "action.transform": {"required": ("target", "to_type"), "optional": ()},
    "action.teleport": {"required": ("target", "to"), "optional": ()},
    "action.set_var": {"required": ("name", "op", "value"), "optional": ()},
    "action.grant_ap": {"required": ("count",), "optional": ("side",)},
    "action.apply_mech": {"required": ("mech",), "optional": ("side", "turns", "reason")},
    "action.emit": {"required": ("event",), "optional": ("payload",)},
    "action.custom": {"required": ("plugin",), "optional": ()},
}

# ── 选择器 ────────────────────────────────────────────────────────
SELECTOR_TYPES: Tuple[str, ...] = ("pieces", "cells", "line", "player")

# ── 区域 / 引用 ───────────────────────────────────────────────────
REGION_KINDS: Tuple[str, ...] = ("rect", "rows", "cols", "cells", "custom")
BUILTIN_REGIONS: Tuple[str, ...] = ("$palace", "$full_board", "$board", "$river")
BUILTIN_REFS: Tuple[str, ...] = (
    "$self", "$dest", "$board", "$side", "$opponent", "$ally", "$any",
    "$achieve", "$forward", "$palace", "$full_board", "$river", "$hand",
)


def primitive_names(domain: str) -> List[str]:
    """给 list_primitives 工具使用（D10 配套）。"""
    table = {
        "move": list(MOVE_PRIMITIVES), "cond": list(CONDITION_PRIMITIVES),
        "goal": list(GOAL_PATTERNS), "turn": list(TURN_PRIMITIVES),
        "mech": list(MECHANISM_PRIMITIVES), "effect": list(EFFECT_EVENTS),
        "action": list(ACTION_PRIMITIVES), "sym": list(SYMS),
    }
    return table.get(domain, [])


__all__ = [
    "SCHEMA_VERSION", "TOP_REQUIRED", "TOP_OPTIONAL", "MOVE_PRIMITIVES",
    "MOVE_KIND_ALIASES", "SYMS", "CONDITION_PRIMITIVES", "CONDITION_ALIASES",
    "LOGICAL_CONDS", "COUNT_OPS", "GOAL_PATTERNS", "DIRECTIONS",
    "TURN_PRIMITIVES", "MECHANISM_PRIMITIVES", "EFFECT_EVENTS",
    "ACTION_PRIMITIVES", "SELECTOR_TYPES", "REGION_KINDS",
    "BUILTIN_REGIONS", "BUILTIN_REFS", "primitive_names",
]
