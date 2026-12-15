"""v4 编译器：game.json → CompiledRules（含已编译的表达式程序）。

三层结构（见设计书 §0）：
  ① 内核（core.lang）固定：表达式求值 + 通用几何/状态读写，不懂任何棋规概念。
  ② defs（数据）：game.json 里的开放原语定义，每条 = 名字 + 形参 + 一段内核表达式。
  ③ 规则分区（数据）：pieces / turn / goal / effects / ai … 直接写表达式或调用 defs。

编译 = 结构校验 + 表达式编译（未知名字/参数个数/结构错误 → 带 path+constraint+
suggestion+example 的报错）+ 语义检查（defs 递归环、effects 事件环、棋子/阵营引用）。
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import errors as E
from .expr import DefSpec, ExprCtx, compile_expr
from .geometry import SYMS, Board, Region
from .ops import OPS, SPECIAL_FORMS

SCHEMA_VERSION = "v4"
SCHEMA_ACCEPTED = ("v4", "v4.0", "4")

TOP_REQUIRED = ("_schema", "meta", "board", "pieces", "setup", "turn", "goal",
                "effects", "ai")
TOP_OPTIONAL = ("defs", "description", "plugins_registry", "plugins", "mechanisms",
                "place_targets")

# effects 事件表（别名容错：move / on_move / effect.on_move 都认）
EVENTS = ("on_move", "on_place", "on_capture", "on_turn_start", "on_turn_end",
          "on_turn_skip")
EVENT_ALIASES = {
    "move": "on_move", "moved": "on_move", "placed": "on_place", "place": "on_place",
    "capture": "on_capture", "captured": "on_capture",
    "turn_start": "on_turn_start", "turn_end": "on_turn_end",
    "skip": "on_turn_skip", "turn_skip": "on_turn_skip",
    "start": "on_turn_start", "end": "on_turn_end",
}
MUTATING_OPS = tuple(n for n, s in OPS.items() if s.mutates)


class PieceDef:
    __slots__ = ("type", "labels", "attrs", "value", "place", "moves", "description",
                 "place_targets")

    def __init__(self, ptype, labels, attrs, value, place, moves, description="",
                 place_targets=None):
        self.type = ptype
        self.labels = labels
        self.attrs = attrs
        self.value = value
        self.place = place
        self.moves = moves            # list[Callable]（已编译表达式）
        self.description = description
        self.place_targets = place_targets   # Callable | None（该棋子的落点限制）

    def label(self, side: Optional[str]) -> str:
        if side is not None and side in self.labels:
            return str(self.labels[side])
        for v in self.labels.values():
            return str(v)
        return str(self.type)


class CompiledRules:
    """不可变编译产物：数据分区 + 已编译表达式程序 + 静态棋盘几何。"""

    def __init__(self, *, schema, source_hash, compiled_at, sections, board, pieces,
                 defs, setup, turn, goal, effects, ai, meta, sides, plugins, plugins_registry,
                 place_targets=None, setup_vars=None):
        self.schema = schema
        self.source_hash = source_hash
        self.compiled_at = compiled_at
        self.sections = sections
        self.board = board
        self.pieces: Dict[str, PieceDef] = pieces
        self.defs: Dict[str, DefSpec] = defs
        self.setup = setup
        self.turn = turn
        self.goal = goal
        self.effects = effects
        self.ai = ai
        self.meta = meta
        self.sides: Tuple[str, ...] = tuple(sides)
        self.plugins = plugins
        self.plugins_registry = plugins_registry
        self.place_targets = place_targets
        self.setup_vars = dict(setup_vars or {})
        # 交互模式：任一棋子用「落子」进场 → place
        self.interaction = "place" if any(p.place for p in pieces.values()) else "move"

    # ── 兼容 dict 读法（工具层/旧调用点）────────────────────────────
    def get(self, key: str, default: Any = None) -> Any:
        if key == "sections":
            return self.sections
        if key == "source_hash":
            return self.source_hash
        if key == "schema":
            return self.schema
        return self.sections.get(key, default)

    def __getitem__(self, key: str) -> Any:
        val = self.get(key, _MISSING)
        if val is _MISSING:
            raise KeyError(key)
        return val

    def summary(self) -> Dict[str, Any]:
        return {"schema": self.schema, "source_hash": self.source_hash,
                "interaction": self.interaction,
                "sections": list(self.sections.keys()),
                "defs": sorted(self.defs.keys())}


_MISSING = object()


class _Ctx:
    def __init__(self):
        self.errors: List[dict] = []
        self.warnings: List[dict] = []

    def err(self, code, path, constraint, suggestion, example=None):
        self.errors.append(E.make_error(code, path, constraint, suggestion, example))

    def warn(self, code, path, message):
        self.warnings.append(E.make_warning(code, path, message))


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return _is_int(v) or isinstance(v, float)


def _is_pair(v) -> bool:
    return isinstance(v, (list, tuple)) and len(v) == 2 and all(_is_int(x) for x in v)


def _unknown_keys(ctx: _Ctx, obj: Any, allowed: Sequence[str], path: str) -> None:
    if not isinstance(obj, dict):
        return
    allow = set(allowed)
    for key in obj:
        if key.startswith("_"):
            continue
        if key not in allow:
            ctx.err("E_SCHEMA_UNKNOWN_KEY", f"{path}.{key}",
                    f"允许的字段: {', '.join(sorted(allow))}",
                    f"删除未知字段 {key}，或改名为上列之一（防拼写错误）。")


def _source_hash(game: Dict[str, Any]) -> str:
    payload = json.dumps(game, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ══════════════════════════════════════════════════════════════════
# 棋盘 / 区域
# ══════════════════════════════════════════════════════════════════
def _cells_of(spec: Any, width: int, height: int, ctx: _Ctx, path: str) -> Optional[frozenset]:
    if not isinstance(spec, dict):
        ctx.err("E_SCHEMA_TYPE", path, "区域必须是对象",
                '写成 {"rect": [[x1,y1],[x2,y2]]} 或 {"cells": [[x,y], ...]}。')
        return None
    cells = set()
    if "rect" in spec:
        rect = spec["rect"]
        if (isinstance(rect, (list, tuple)) and len(rect) == 2
                and _is_pair(rect[0]) and _is_pair(rect[1])):
            (x1, y1), (x2, y2) = rect
            cells |= {(x, y) for x in range(min(x1, x2), max(x1, x2) + 1)
                      for y in range(min(y1, y2), max(y1, y2) + 1)}
        else:
            ctx.err("E_SCHEMA_TYPE", f"{path}.rect", "rect 必须是 [[x1,y1],[x2,y2]]",
                    '写成 {"rect": [[3, 7], [5, 9]]}。')
    if "rows" in spec:
        rows = spec["rows"]
        if isinstance(rows, (list, tuple)):
            lo, hi = (rows[0], rows[1]) if len(rows) >= 2 else (rows[0], rows[0])
        else:
            lo, hi = rows, rows
        cells |= {(x, y) for x in range(width) for y in range(int(lo), int(hi) + 1)}
    if "cols" in spec:
        cols = spec["cols"]
        if isinstance(cols, (list, tuple)):
            lo, hi = (cols[0], cols[1]) if len(cols) >= 2 else (cols[0], cols[0])
        else:
            lo, hi = cols, cols
        cells |= {(x, y) for x in range(int(lo), int(hi) + 1) for y in range(height)}
    if "cells" in spec:
        for c in spec.get("cells") or []:
            if _is_pair(c):
                cells.add((int(c[0]), int(c[1])))
            else:
                ctx.err("E_SCHEMA_TYPE", f"{path}.cells", "cells 的元素必须是 [x, y]",
                        '写成 {"cells": [[0,0],[1,0]]}。')
    if not cells and not any(k in spec for k in ("rect", "rows", "cols", "cells")):
        ctx.err("E_SCHEMA_REQUIRED", path,
                "区域必须有 rect / rows / cols / cells 之一（或按阵营分支）",
                '写成 {"rect": [[3, 7], [5, 9]]}。',
                {"rect": [[3, 7], [5, 9]]})
        return None
    out = set()
    for (x, y) in cells:
        if 0 <= x < width and 0 <= y < height:
            out.add((x, y))
    return frozenset(out)


def _compile_regions(board_raw: dict, width: int, height: int, sides: Sequence[str],
                     ctx: _Ctx) -> Dict[str, Region]:
    regions: Dict[str, Region] = {}
    raw = board_raw.get("regions") or {}
    if not isinstance(raw, dict):
        ctx.err("E_SCHEMA_TYPE", "board.regions", "regions 必须是 对象（名字 → 区域）",
                '写成 {"regions": {"palace_red": {"rect": [[3,7],[5,9]]}}}。')
        raw = {}
    for name, spec in raw.items():
        path = f"board.regions.{name}"
        if isinstance(spec, dict) and any(k in spec for k in ("rect", "rows", "cols", "cells")):
            cells = _cells_of(spec, width, height, ctx, path)
            if cells is not None:
                regions[name] = Region(cells=cells)
            continue
        # 按阵营分支：{"red": {...}, "black": {...}} 或 {"by_side": {...}}
        by = spec.get("by_side") if isinstance(spec, dict) and "by_side" in spec else spec
        if isinstance(by, dict) and by and set(by.keys()) <= set(sides):
            resolved = {}
            for side, sub in by.items():
                cells = _cells_of(sub, width, height, ctx, f"{path}.{side}")
                if cells is not None:
                    resolved[side] = cells
            regions[name] = Region(by_side=resolved)
            continue
        ctx.err("E_SCHEMA_TYPE", path,
                "区域必须是 rect/rows/cols/cells 之一，或按阵营分支 {side: 区域}",
                '写成 {"rect": [[3,7],[5,9]]} 或 {"red": {...}, "black": {...}}。')
    # 兼容 v3 的 board.palaces → 区域 "palace"（按阵营）
    palaces = board_raw.get("palaces")
    if isinstance(palaces, dict) and "palace" not in regions:
        by_side = {}
        for side, cfg in palaces.items():
            if not isinstance(cfg, dict):
                continue
            rect = cfg.get("rect")
            if not rect and cfg.get("top_left") and cfg.get("bottom_right"):
                rect = [cfg["top_left"], cfg["bottom_right"]]
            if rect:
                cells = _cells_of({"rect": rect}, width, height, ctx, f"board.palaces.{side}")
                if cells is not None:
                    by_side[side] = cells
        if by_side:
            regions["palace"] = Region(by_side=by_side)
    return regions


def _river_line(board_raw: dict) -> Optional[int]:
    river = board_raw.get("river")
    if isinstance(river, dict):
        if _is_int(river.get("line")):
            return int(river["line"])
        rows = river.get("between_rows")
        if isinstance(rows, (list, tuple)) and len(rows) == 2 and all(_is_int(x) for x in rows):
            return int(rows[1])
    if _is_num(river):
        return int(river)
    return None


# ══════════════════════════════════════════════════════════════════
# 主入口
# ══════════════════════════════════════════════════════════════════
def compile_game(game: dict, game_id: str = "xiangqi") -> E.CompilationResult:
    ctx = _Ctx()
    if not isinstance(game, dict):
        ctx.err("E_SCHEMA_TYPE", "$", "顶层必须是 JSON 对象", "用 { ... } 包裹全部规则分区。")
        return E.CompilationResult(False, ctx.errors, ctx.warnings, None, game_id)

    for key in TOP_REQUIRED:
        if key not in game:
            ctx.err("E_SCHEMA_REQUIRED", key, f"缺少顶层分区 {key}",
                    f'在 game.json 顶层补上 "{key}" 分区。')
    _unknown_keys(ctx, game, TOP_REQUIRED + TOP_OPTIONAL, "$")

    schema = game.get("_schema")
    if schema is not None and str(schema).lower() not in SCHEMA_ACCEPTED:
        ctx.err("E_SCHEMA_TYPE", "_schema", f'_schema 必须为 "{SCHEMA_VERSION}"',
                f'把 "_schema" 改为 "{SCHEMA_VERSION}"。', {"_schema": SCHEMA_VERSION})

    # ── turn.order（后面多处依赖）──
    turn_raw = game.get("turn") if isinstance(game.get("turn"), dict) else {}
    order = turn_raw.get("order")
    if not isinstance(order, list) or len(order) < 1 or not all(isinstance(x, str) for x in order):
        ctx.err("E_SCHEMA_REQUIRED", "turn.order", "turn.order 必须是非空字符串数组",
                '写成 "order": ["red", "black"]。')
        order = []
    sides = [str(s) for s in order]
    first = turn_raw.get("first") or (sides[0] if sides else "red")
    if sides and first not in sides:
        ctx.err("E_REF_UNRESOLVED", "turn.first", "first 必须是 turn.order 里的阵营",
                f"把 first 改为 {sides!r} 之一。")

    # ── board ──
    board_raw = game.get("board") if isinstance(game.get("board"), dict) else {}
    size = board_raw.get("size")
    width = board_raw.get("width")
    height = board_raw.get("height")
    geom = board_raw.get("geometry") if isinstance(board_raw.get("geometry"), dict) else {}
    if isinstance(size, (list, tuple)) and len(size) == 2 and all(_is_int(x) for x in size):
        width, height = size[0], size[1]
    width = int(width or geom.get("width") or 9)
    height = int(height or geom.get("height") or 10)
    if width < 1 or height < 1:
        ctx.err("E_SCHEMA_TYPE", "board.size", "棋盘尺寸必须是正整数",
                '写成 "size": [9, 10]。')
        width, height = 9, 10
    regions = _compile_regions(board_raw, width, height, sides, ctx)
    board = Board(width, height, regions, _river_line(board_raw), sides)

    # ── defs（先声明，再编译 body）──
    defs: Dict[str, DefSpec] = {}
    defs_raw = game.get("defs")
    if defs_raw is None:
        defs_raw = {}
    if not isinstance(defs_raw, dict):
        ctx.err("E_SCHEMA_TYPE", "defs", "defs 必须是 对象（名字 → 定义）",
                '写成 {"defs": {"名字": {"params": [...], "doc": "...", "body": ...}}}。')
        defs_raw = {}
    for name, spec in defs_raw.items():
        path = f"defs.{name}"
        if not isinstance(spec, dict):
            ctx.err("E_SCHEMA_TYPE", path, "定义必须是对象",
                    '写成 {"params": ["pos"], "doc": "...", "body": {...}}。')
            continue
        _unknown_keys(ctx, spec, ("params", "code", "doc", "body", "returns", "description"), path)
        params = spec.get("params") or []
        if not isinstance(params, list) or any(not isinstance(p, str) for p in params):
            ctx.err("E_SCHEMA_TYPE", f"{path}.params", "params 必须是字符串数组",
                    '写成 "params": ["pos", "side"]。')
            params = []
        code = spec.get("code") or []
        if not isinstance(code, list) or any(c not in params for c in code):
            ctx.err("E_SCHEMA_TYPE", f"{path}.code",
                    "code 必须是 params 的子集（声明哪些形参是「代码参数」）",
                    '写成 "code": ["when"]，且 "when" 出现在 params 里。')
            code = []
        if "body" not in spec:
            ctx.err("E_SCHEMA_REQUIRED", f"{path}.body", "定义必须有 body 表达式",
                    '补上 "body": {...}。')
        defs[name] = DefSpec(name, params, code, str(spec.get("doc") or ""), path)

    def _compile_defs() -> None:
        for name, spec in defs.items():
            # locals_=spec.params：def 形参（含 code 形参）进词法作用域，
            # {"var": "pos"} 才认识自己的形参（未知名一律 E_REF_UNRESOLVED）
            body_ctx = ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="def", current_def=spec,
                               locals_=spec.params)
            spec.body = compile_expr(defs_raw[name].get("body"), body_ctx, f"{spec.path}.body")
            spec.mutates = body_ctx.mutated
        # 传递 mutates（不动点）
        changed = True
        while changed:
            changed = False
            for spec in defs.values():
                if spec.mutates:
                    continue
                for called, _path in spec.calls:
                    target = defs.get(called)
                    if target is not None and target.mutates:
                        spec.mutates = True
                        changed = True
                        break

    _compile_defs()

    # ── pieces ──
    pieces: Dict[str, PieceDef] = {}
    pieces_raw = game.get("pieces")
    if not isinstance(pieces_raw, dict) or not pieces_raw:
        ctx.err("E_SCHEMA_REQUIRED", "pieces",
                "pieces 必须是非空对象（棋子类型 → 定义）",
                '至少定义一种棋子，例如 "stone": {"labels": {...}, "moves": [...]}。')
        pieces_raw = {}
    for ptype, entry in pieces_raw.items():
        path = f"pieces.{ptype}"
        if not isinstance(entry, dict):
            ctx.err("E_SCHEMA_TYPE", path, "棋子定义必须是对象",
                    '写成 {"labels": {...}, "attrs": {...}, "moves": [...]}。')
            continue
        _unknown_keys(ctx, entry, ("labels", "attrs", "attributes", "modifiers", "moves",
                                   "value", "place", "place_targets", "description",
                                   "display"), path)
        labels = entry.get("labels") or {}
        if not isinstance(labels, dict):
            ctx.err("E_SCHEMA_TYPE", f"{path}.labels", "labels 必须是 阵营→显示名 的对象",
                    '写成 "labels": {"red": "車", "black": "車"}。')
            labels = {}
        attrs: Dict[str, Any] = {}
        for src in ("attrs", "attributes", "modifiers"):
            if isinstance(entry.get(src), dict):
                attrs.update(entry[src])
        # 落子类棋子（place/place_targets）可以没有 moves：它的「走法」就是往哪落
        place_raw = entry.get("place")
        place_targets_raw = entry.get("place_targets")
        if isinstance(place_raw, dict):
            if "targets" in place_raw and place_targets_raw is None:
                place_targets_raw = place_raw.get("targets")
            place_flag = bool(place_raw.get("enabled", True))
        else:
            place_flag = bool(place_raw)
        moves_raw = entry.get("moves")
        if not isinstance(moves_raw, list):
            if not (place_flag or place_targets_raw is not None):
                ctx.err("E_SCHEMA_REQUIRED", f"{path}.moves",
                        "棋子必须有 moves 数组（每项是一条走法表达式）",
                        '补上 "moves": []（空数组表示该棋子不能移动）；落子类棋子写 "place": true。')
            moves_raw = []
        move_nodes = []
        for i, mv in enumerate(moves_raw):
            node = compile_expr(mv, ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"), f"{path}.moves[{i}]")
            move_nodes.append(node)
        value = entry.get("value", attrs.get("value"))
        if value is None:
            value = 1
        if not _is_num(value):
            ctx.err("E_SCHEMA_TYPE", f"{path}.value", "value 必须是数字（AI 估值为用）",
                    '写成 "value": 100。')
            value = 1
        pt_node = None
        if place_targets_raw is not None:
            pt_node = compile_expr(place_targets_raw, ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"),
                                   f"{path}.place_targets")
            place_flag = True
        pieces[ptype] = PieceDef(ptype, dict(labels), attrs, value, place_flag, move_nodes,
                                 str(entry.get("description") or ""), pt_node)

    # ── setup ──
    setup_raw = game.get("setup") if isinstance(game.get("setup"), dict) else {}
    _unknown_keys(ctx, setup_raw, ("pieces", "description", "vars", "variables"), "setup")
    init = setup_raw.get("pieces")
    if not isinstance(init, list):
        ctx.err("E_SCHEMA_REQUIRED", "setup.pieces", "setup.pieces 必须是数组（可为空）",
                '写成 "pieces": [{"id": "r1", "type": "chariot", "side": "red", "position": [0,9]}]。')
        init = []
    setup: List[dict] = []
    setup_vars: Dict[str, Any] = {}
    if isinstance(setup_raw.get("vars"), dict):
        setup_vars.update(setup_raw.get("vars"))
    if isinstance(setup_raw.get("variables"), dict):
        setup_vars.update(setup_raw.get("variables"))
    seen_ids, seen_pos = set(), set()
    for i, ip in enumerate(init):
        ipath = f"setup.pieces[{i}]"
        if not isinstance(ip, dict):
            ctx.err("E_SCHEMA_TYPE", ipath, "初始棋子必须是对象",
                    '写成 {"id": "...", "type": "...", "side": "...", "position": [x, y]}。')
            continue
        _unknown_keys(ctx, ip, ("id", "type", "side", "position", "name", "is_alive",
                                "custom_properties", "attrs", "overrides"), ipath)
        for key in ("id", "type", "side"):
            if key not in ip:
                ctx.err("E_SCHEMA_REQUIRED", f"{ipath}.{key}", f"初始棋子缺少 {key}",
                        f'给第 {i} 枚棋子补上 "{key}"。')
        pos = ip.get("position")
        if not _is_pair(pos):
            ctx.err("E_SCHEMA_TYPE", f"{ipath}.position", "position 必须是 [x, y] 整数对",
                    '写成 "position": [4, 9]。')
            pos = None
        if pos is not None:
            if not (0 <= pos[0] < width and 0 <= pos[1] < height):
                ctx.err("E_SEMANTIC_INVALID", f"{ipath}.position",
                        f"坐标 {pos} 超出棋盘 {width}x{height}", "把坐标改到棋盘范围内。")
            if (pos[0], pos[1]) in seen_pos:
                ctx.err("E_SEMANTIC_INVALID", f"{ipath}.position", f"坐标 {pos} 已被另一枚棋子占用",
                        "把其中一枚移到空格。")
            seen_pos.add((pos[0], pos[1]))
        pid = ip.get("id")
        if pid in seen_ids:
            ctx.err("E_SEMANTIC_INVALID", f"{ipath}.id", f"棋子 id {pid!r} 重复",
                    "给每枚棋子唯一 id。")
        seen_ids.add(pid)
        if ip.get("type") not in pieces:
            ctx.err("E_REF_UNRESOLVED", f"{ipath}.type",
                    f"棋子类型 {ip.get('type')!r} 未在 pieces 中定义",
                    f"在 pieces 下定义 {ip.get('type')!r}，或修正实例的 type。")
        if sides and ip.get("side") not in sides:
            ctx.err("E_REF_UNRESOLVED", f"{ipath}.side",
                    f"阵营 {ip.get('side')!r} 不在 turn.order 中",
                    f"把 side 改为 {sorted(sides)!r} 之一。")
        setup.append({
            "id": pid, "type": ip.get("type"), "side": ip.get("side"),
            "position": list(pos) if pos else None,
            "name": ip.get("name"), "is_alive": ip.get("is_alive", True),
            "custom_properties": dict(ip.get("custom_properties") or {}),
            "_attrs_extra": dict(ip.get("attrs") or {}),
        })

    # ── turn ──
    _unknown_keys(ctx, turn_raw, ("order", "first", "action_points", "skip", "legal",
                                  "rules", "description"), "turn")
    ap_raw = turn_raw.get("action_points", 1)
    if isinstance(ap_raw, (int, float)) and not isinstance(ap_raw, bool):
        if ap_raw < 0:
            ctx.err("E_COMBINATION_INVALID", "turn.action_points", "行动点不能为负",
                    "改成 1（或写成表达式按回合求值）。")
        ap_node = None
        ap_value = int(ap_raw)
    else:
        ap_node = compile_expr(ap_raw, ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"),
                               "turn.action_points")
        ap_value = None
    skip_node = (compile_expr(turn_raw.get("skip"), ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"),
                              "turn.skip") if turn_raw.get("skip") is not None else None)
    legal_node = (compile_expr(turn_raw.get("legal"), ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"),
                               "turn.legal") if turn_raw.get("legal") is not None else None)
    turn = {"order": sides, "first": first, "action_points_node": ap_node,
            "action_points": ap_value, "skip": skip_node, "legal": legal_node}

    # ── goal ──
    goal_raw = game.get("goal") if isinstance(game.get("goal"), dict) else {}
    _unknown_keys(ctx, goal_raw, ("win", "lose", "draw"), "goal")
    goal: Dict[str, List[dict]] = {"win": [], "lose": [], "draw": []}
    goal_ids = set()
    for section in ("win", "lose", "draw"):
        arr = goal_raw.get(section) or []
        if not isinstance(arr, list):
            ctx.err("E_SCHEMA_TYPE", f"goal.{section}", "必须是数组",
                    '写成 "win": [{"id": "...", "when": {...}}]。')
            continue
        for i, entry in enumerate(arr):
            path = f"goal.{section}[{i}]"
            if not isinstance(entry, dict):
                ctx.err("E_SCHEMA_TYPE", path, "目标必须是对象",
                        '写成 {"id": "win_by_line", "when": {...}}。')
                continue
            _unknown_keys(ctx, entry, ("id", "display", "priority", "when", "for", "description"),
                          path)
            if "id" not in entry:
                ctx.err("E_SCHEMA_REQUIRED", f"{path}.id", "目标必须有唯一 id",
                        '补上 "id": "five_in_row"。', {"id": "five_in_row"})
            if "when" not in entry:
                ctx.err("E_SCHEMA_REQUIRED", f"{path}.when",
                        "目标必须有 when 表达式（求值为真即达成）",
                        '补上 "when": {"any": [...]}。')
            gid = entry.get("id")
            if gid in goal_ids:
                ctx.err("E_SEMANTIC_INVALID", f"{path}.id", f"目标 id {gid!r} 重复",
                        "给每个目标唯一 id。")
            goal_ids.add(gid)
            when_node = compile_expr(entry.get("when"), ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"),
                                     f"{path}.when")
            for_spec = entry.get("for")
            if for_spec not in (None, "$side", "$any", "$self", "$opponent") \
                    and for_spec not in sides:
                ctx.err("E_REF_UNRESOLVED", f"{path}.for",
                        'for 只能是省略 / "$side" / "$opponent" / 某个阵营名',
                        f'把 for 改成 "$side" 或 {sides!r} 之一。')
            prio = entry.get("priority", 99)
            if not _is_int(prio):
                ctx.err("E_SCHEMA_TYPE", f"{path}.priority", "priority 必须是整数",
                        '写成 "priority": 1。')
                prio = 99
            goal[section].append({
                "id": gid or f"{section}_{i}", "display": entry.get("display"),
                "priority": prio, "for": for_spec, "when": when_node,
            })

    # ── effects ──
    effects_raw = game.get("effects")
    if effects_raw is None:
        effects_raw = []
    if not isinstance(effects_raw, list):
        ctx.err("E_SCHEMA_TYPE", "effects", "effects 必须是数组",
                '写成 "effects": [{"on": "on_move", "do": [...]}]。')
        effects_raw = []
    effects: List[dict] = []
    for i, raw in enumerate(effects_raw):
        path = f"effects[{i}]"
        if not isinstance(raw, dict):
            ctx.err("E_SCHEMA_TYPE", path, "效果必须是对象",
                    '写成 {"on": "on_move", "when": ..., "do": [...]}。')
            continue
        _unknown_keys(ctx, raw, ("id", "on", "when", "do", "description"), path)
        event = raw.get("on")
        if isinstance(event, str):
            ev = event.strip()
            ev = EVENT_ALIASES.get(ev, ev)
            if ev.startswith("effect."):
                ev = ev[len("effect."):]
            event = EVENT_ALIASES.get(ev, ev)
        if event not in EVENTS:
            ctx.err("E_PRIMITIVE_UNKNOWN", f"{path}.on",
                    "on 必须是事件之一: " + " | ".join(EVENTS),
                    f"把 {raw.get('on')!r} 改成 on_move / on_capture / on_place / "
                    f"on_turn_start / on_turn_end。",
                    {"on": "on_capture"})
            continue
        when_node = (compile_expr(raw.get("when"), ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"),
                                  f"{path}.when") if raw.get("when") is not None else None)
        actions = raw.get("do")
        if not isinstance(actions, list) or not actions:
            ctx.err("E_SCHEMA_REQUIRED", f"{path}.do", "效果必须含非空 do 数组",
                    '补上 "do": [{"set_var": {"name": "score", "op": "+=", "value": 1}}]。')
            actions = []
        do_nodes = []
        for j, act in enumerate(actions):
            do_nodes.append(compile_expr(act, ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="do"),
                                         f"{path}.do[{j}]"))
        effects.append({"id": raw.get("id") or f"effect_{i}", "on": event,
                        "when": when_node, "do": do_nodes})

    # ── place_targets（顶层落点限制，按 side 求值）──
    place_targets_node = None
    if game.get("place_targets") is not None:
        place_targets_node = compile_expr(game.get("place_targets"),
                                          ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"),
                                          "place_targets")

    # ── ai ──
    ai_raw = game.get("ai") if isinstance(game.get("ai"), dict) else {}
    ai = dict(ai_raw)
    if "eval" in ai_raw:
        ai["eval"] = compile_expr(ai_raw["eval"], ExprCtx(ctx.errors, defs, warnings=ctx.warnings, mode="read"),
                                  "ai.eval")
    if "human_side" in ai_raw and sides and ai_raw["human_side"] not in sides:
        ctx.err("E_REF_UNRESOLVED", "ai.human_side", "human_side 必须是 turn.order 里的阵营",
                f"改成 {sides!r} 之一。")

    # ── meta ──
    meta = dict(game.get("meta") or {}) if isinstance(game.get("meta"), dict) else {}

    # ── 语义检查 ──
    if not goal["win"]:
        ctx.err("E_SEMANTIC_INVALID", "goal.win", "必须至少声明一个 win 目标",
                '补上 {"id": "win", "when": {...}}。')
    _check_def_cycles(defs, ctx)
    _check_effect_cycles(effects, effects_raw, ctx)

    if ctx.errors:
        return E.CompilationResult(False, ctx.errors, ctx.warnings, None, game_id)

    pieces_json = {}
    for ptype, p in pieces.items():
        raw_entry = pieces_raw.get(ptype) or {}
        pieces_json[ptype] = {"labels": p.labels, "attrs": p.attrs, "value": p.value,
                              "place": p.place, "moves": raw_entry.get("moves") or [],
                              "description": p.description}
    sections = {
        "board": {"size": [width, height], "width": width, "height": height,
                  "river": board_raw.get("river") or {},
                  "regions": board_raw.get("regions") or {},
                  "appearance": board_raw.get("appearance") or {}},
        "place_targets": game.get("place_targets"),
        "pieces": pieces_json,
        "setup": {"pieces": [{k: v for k, v in s.items() if not k.startswith("_")}
                             for s in setup],
                  "vars": dict(setup_vars)},
        "defs": {name: {"params": list(spec.params), "code": sorted(spec.code),
                        "doc": spec.doc} for name, spec in defs.items()},
        "turn": {k: turn_raw.get(k) for k in ("order", "first", "action_points", "skip", "legal")
                 if k in turn_raw},
        "goal": {sec: [{k: v for k, v in e.items() if k != "when"}
                       | {"when": _raw_goal_when(game, sec, i)}
                       for i, e in enumerate(goal[sec])] for sec in ("win", "lose", "draw")},
        "effects": [{**{k: v for k, v in (effects_raw[i] or {}).items() if k != "do"},
                     "do": list(effects_raw[i].get("do") or [])}
                    for i in range(len(effects))],
        "ai": {k: v for k, v in ai_raw.items() if k != "eval"},
        "meta": meta,
        "plugins_registry": list(game.get("plugins_registry") or []),
        "plugins": game.get("plugins") or {},
    }
    compiled = CompiledRules(
        schema=SCHEMA_VERSION,
        source_hash=_source_hash(game),
        compiled_at=datetime.now(timezone.utc).isoformat(),
        sections=sections,
        board=board,
        pieces=pieces,
        defs=defs,
        setup=setup,
        turn=turn,
        goal=goal,
        effects=effects,
        ai=ai,
        meta=meta,
        sides=sides,
        plugins=game.get("plugins") or {},
        plugins_registry=list(game.get("plugins_registry") or []),
        place_targets=place_targets_node,
        setup_vars=setup_vars,
    )
    return E.CompilationResult(True, [], ctx.warnings, compiled, game_id)


def _raw_goal_when(game: dict, section: str, i: int) -> Any:
    try:
        return ((game.get("goal") or {}).get(section) or [])[i].get("when")
    except (IndexError, KeyError, AttributeError, TypeError):
        return None


def _check_def_cycles(defs: Dict[str, DefSpec], ctx: _Ctx) -> None:
    state: Dict[str, int] = {}
    stack: List[str] = []

    def dfs(name: str) -> Optional[List[str]]:
        st = state.get(name, 0)
        if st == 1:
            return stack[stack.index(name):] + [name]
        if st == 2:
            return None
        state[name] = 1
        stack.append(name)
        spec = defs.get(name)
        for called, _path in (spec.calls if spec else []):
            if called not in defs:
                continue
            cyc = dfs(called)
            if cyc:
                return cyc
        stack.pop()
        state[name] = 2
        return None

    for name in defs:
        cyc = dfs(name)
        if cyc:
            ctx.err("E_CIRCULAR_DEF", f"defs.{cyc[0]}",
                    "定义之间存在无限递归：" + " → ".join(cyc),
                    "改成「有界」表达：用 map/filter/any/count 之类的集合算子，"
                    "或把递归层级写成显式参数并在调用处限定层数。")
            return


def _check_effect_cycles(effects: List[dict], effects_raw: List[Any], ctx: _Ctx) -> None:
    """emit 的事件图不能成环（运行期另有深度熔断，这里提前报错）。"""
    graph: Dict[str, List[str]] = {}
    for eff in effects:
        graph.setdefault(eff["on"], [])
    for i, eff in enumerate(effects):
        raw = effects_raw[i] if i < len(effects_raw) and isinstance(effects_raw[i], dict) else {}
        for target in _emits(raw.get("do")):
            graph.setdefault(eff["on"], []).append(target)
    visiting: set = set()
    visited: set = set()

    def dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in graph.get(node, []):
            if nxt in graph and dfs(nxt):
                return True
        visiting.discard(node)
        visited.add(node)
        return False

    for ev in list(graph):
        if dfs(ev):
            ctx.err("E_CIRCULAR_EFFECT", f"effects[].on={ev}",
                    "效果事件存在循环触发（没有任何终止条件）",
                    "删掉自触发的 emit，或给效果加 when 条件作为终止闸门。")
            return


def _emits(node) -> List[str]:
    """从原始 JSON 里找 emit 的目标事件（编译后节点是闭包）。"""
    out: List[str] = []

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "emit" and isinstance(v, str):
                    out.append(EVENT_ALIASES.get(v, v))
                elif k == "emit" and isinstance(v, dict):
                    ev = v.get("event")
                    if isinstance(ev, str):
                        out.append(EVENT_ALIASES.get(ev, ev))
                walk(v)
        elif isinstance(x, list):
            for it in x:
                walk(it)

    walk(node)
    return out


def load_game(game_path) -> Dict[str, Any]:
    from pathlib import Path
    p = Path(game_path)
    if not p.is_file():
        raise FileNotFoundError(f"game.json 不存在: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


__all__ = ["compile_game", "load_game", "CompiledRules", "PieceDef",
           "SCHEMA_VERSION", "EVENTS", "TOP_REQUIRED", "TOP_OPTIONAL", "MUTATING_OPS"]
