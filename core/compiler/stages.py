"""五阶段编译流水线：Schema → 原语 → 引用 → 组合 → 语义。

设计纪律：
  · 每个阶段把发现的全部错误聚合到 ctx.errors，不遇错即停；
  · 规范化结果写进 ctx.norm，只有零错误时才产出 CompiledRules；
  · 未知原语/未知 sym/未知引用一律报错，禁止静默忽略。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from . import catalog as C
from .errors import make_error, make_warning


@dataclass
class CompileContext:
    game: Dict[str, Any]
    norm: Dict[str, Any] = field(default_factory=dict)
    errors: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[Dict[str, Any]] = field(default_factory=list)
    var_reads: Set[str] = field(default_factory=set)
    var_writes: Set[str] = field(default_factory=set)
    plugin_refs: Set[str] = field(default_factory=set)

    def err(self, code: str, path: str, constraint: str,
            suggestion: str, example: Any = None) -> None:
        self.errors.append(make_error(code, path, constraint, suggestion, example))

    def warn(self, code: str, path: str, message: str) -> None:
        self.warnings.append(make_warning(code, path, message))


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return _is_int(v) or isinstance(v, float)


def _is_pair(v: Any) -> bool:
    return isinstance(v, (list, tuple)) and len(v) == 2 and all(_is_int(x) for x in v)


def _type_err(ctx: CompileContext, path: str, value: Any, expected: str) -> bool:
    ctx.err("E_SCHEMA_TYPE", path, f"字段类型必须为 {expected}",
            f"把 {path} 改成 {expected} 类型；当前实际类型为 {type(value).__name__}。")
    return True


def _unknown_keys(ctx: CompileContext, obj: Any, allowed: Iterable[str],
                  path: str, prefix: str = "") -> None:
    if not isinstance(obj, dict):
        return
    allow = set(allowed)
    for key in obj:
        if key.startswith("_"):
            continue
        if key not in allow:
            ctx.err(
                "E_SCHEMA_UNKNOWN_KEY", f"{path}.{prefix}{key}",
                f"允许的字段: {', '.join(sorted(allow))}",
                f"删除未知字段 {key}，或改名为上列之一（用于防拼写错误）。",
            )


# ══════════════════════════════════════════════════════════════════
# 阶段 1：Schema 校验（字段类型 / 必填 / 未知键）
# ══════════════════════════════════════════════════════════════════
def stage1_schema(ctx: CompileContext) -> None:
    g = ctx.game
    if not isinstance(g, dict):
        ctx.err("E_SCHEMA_TYPE", "$", "顶层必须是 JSON 对象",
                "用 { ... } 包裹全部规则分区。")
        return

    for key in C.TOP_REQUIRED:
        if key not in g:
            ctx.err("E_SCHEMA_REQUIRED", key, f"缺少顶层分区 {key}",
                    f"在 game.json 顶层补上 \"{key}\" 分区。")
    _unknown_keys(ctx, g, C.TOP_REQUIRED + C.TOP_OPTIONAL, "$")

    if "_schema" in g and g["_schema"] != C.SCHEMA_VERSION:
        ctx.err("E_SCHEMA_TYPE", "_schema", f"_schema 必须为 {C.SCHEMA_VERSION!r}",
                f'把 "_schema" 改为 "{C.SCHEMA_VERSION}"。',
                {"_schema": C.SCHEMA_VERSION})

    # ── board ──
    board = g.get("board") or {}
    if not isinstance(board, dict):
        ctx.err("E_SCHEMA_TYPE", "board", "board 必须是对象", "改成 \"board\": { ... }。")
        board = {}
    _unknown_keys(ctx, board, ("size", "river", "palaces", "regions", "appearance", "geometry"), "board")
    size = board.get("size")
    if size is not None and (not isinstance(size, list) or len(size) != 2 or not all(_is_int(x) and x > 0 for x in size)):
        _type_err(ctx, "board.size", size, "[正整数宽, 正整数高]")
    for name in ("river", "palaces", "regions", "appearance"):
        if name in board and not isinstance(board[name], dict):
            _type_err(ctx, f"board.{name}", board[name], "对象")

    # ── pieces ──
    pieces = g.get("pieces") or {}
    if not isinstance(pieces, dict) or not pieces:
        ctx.err("E_SCHEMA_REQUIRED", "pieces", "pieces 必须是非空对象（棋子类型→定义）",
                "至少定义一种棋子，例如 \"soldier\": {\"labels\":{...},\"moves\":[...]}。")
        pieces = {}
    for ptype, entry in pieces.items():
        pth = f"pieces.{ptype}"
        if not isinstance(entry, dict):
            _type_err(ctx, pth, entry, "棋子定义对象")
            continue
        _unknown_keys(ctx, entry, ("labels", "moves", "attributes", "modifiers",
                                   "value", "display", "description"), pth)
        labels = entry.get("labels")
        if labels is not None and not isinstance(labels, dict):
            _type_err(ctx, f"{pth}.labels", labels, "阵营→显示名 的对象")
        moves = entry.get("moves")
        if not isinstance(moves, list):
            ctx.err("E_SCHEMA_REQUIRED", f"{pth}.moves", "棋子必须有 moves 数组",
                    f"在 {pth} 下补 \"moves\": []（空数组表示该棋子不能移动）。")
        for name in ("attributes", "modifiers"):
            if name in entry and not isinstance(entry[name], dict):
                _type_err(ctx, f"{pth}.{name}", entry[name], "对象")

    # ── setup ──
    setup = g.get("setup") or {}
    if not isinstance(setup, dict):
        _type_err(ctx, "setup", setup, "对象")
        setup = {}
    _unknown_keys(ctx, setup, ("pieces", "description"), "setup")
    init_pieces = setup.get("pieces")
    if not isinstance(init_pieces, list):
        ctx.err("E_SCHEMA_REQUIRED", "setup.pieces", "setup.pieces 必须是数组（可为空）",
                "改成 \"pieces\": [ {id,type,side,position}, ... ]。")
        init_pieces = []
    for i, ip in enumerate(init_pieces):
        ipth = f"setup.pieces[{i}]"
        if not isinstance(ip, dict):
            _type_err(ctx, ipth, ip, "棋子实例对象")
            continue
        _unknown_keys(ctx, ip, ("id", "type", "side", "position", "name",
                                "is_alive", "custom_properties", "overrides"), ipth)
        for key in ("id", "type", "side"):
            if key not in ip:
                ctx.err("E_SCHEMA_REQUIRED", f"{ipth}.{key}", f"初始棋子缺少 {key}",
                        f"给第 {i} 枚棋子补上 \"{key}\"。")
        if "position" not in ip:
            ctx.err("E_SCHEMA_REQUIRED", f"{ipth}.position", "初始棋子缺少 position",
                    "补上 \"position\": [x, y]。")
        elif not _is_pair(ip["position"]):
            _type_err(ctx, f"{ipth}.position", ip["position"], "[x, y] 整数对")

    # ── turn ──
    turn = g.get("turn") or {}
    if not isinstance(turn, dict):
        _type_err(ctx, "turn", turn, "对象")
        turn = {}
    _unknown_keys(ctx, turn, ("order", "first", "action_points", "rules"), "turn")
    order = turn.get("order")
    if not isinstance(order, list) or len(order) < 1 or not all(isinstance(x, str) for x in order):
        ctx.err("E_SCHEMA_REQUIRED", "turn.order", "turn.order 必须是非空字符串数组",
                "例如 \"order\": [\"red\", \"black\"]。")
    if "first" in turn and turn["first"] not in (order or []):
        ctx.err("E_REF_UNRESOLVED", "turn.first", "first 必须是 turn.order 中的阵营",
                f"把 first 改为 {order!r} 之一。")
    ap = turn.get("action_points", 1)
    if not isinstance(ap, (int, dict)) or (isinstance(ap, int) and ap < 0):
        _type_err(ctx, "turn.action_points", ap, "非负整数或对象")
    rules = turn.get("rules", [])
    if not isinstance(rules, list):
        _type_err(ctx, "turn.rules", rules, "数组")

    # ── goal ──
    goal = g.get("goal") or {}
    if not isinstance(goal, dict):
        _type_err(ctx, "goal", goal, "对象")
        goal = {}
    _unknown_keys(ctx, goal, ("win", "lose", "draw"), "goal")
    for section in ("win", "lose", "draw"):
        val = goal.get(section, [])
        if not isinstance(val, list):
            _type_err(ctx, f"goal.{section}", val, "数组")

    # ── mechanisms / effects / ai ──
    for section in ("mechanisms", "effects"):
        val = g.get(section, [])
        if not isinstance(val, list):
            _type_err(ctx, section, val, "数组")
    ai = g.get("ai") or {}
    if not isinstance(ai, dict):
        _type_err(ctx, "ai", ai, "对象")

    # ── 规范化骨架 ──
    width, height = (9, 10)
    if isinstance(size, list) and len(size) == 2 and all(_is_int(x) for x in size):
        width, height = size
    geom = board.get("geometry") or {}
    if isinstance(geom, dict):
        width = int(geom.get("width") or width)
        height = int(geom.get("height") or height)

    ctx.norm = {
        "board": {
            "size": [width, height], "width": width, "height": height,
            "river": board.get("river") or {},
            "palaces": board.get("palaces") or (geom.get("palace") if isinstance(geom.get("palace"), dict) else {}) or {},
            "regions": board.get("regions") or (geom.get("regions") if isinstance(geom.get("regions"), dict) else {}) or {},
            "appearance": board.get("appearance") or {},
            "setup": [dict(ip) for ip in init_pieces if isinstance(ip, dict)],
        },
        "moves": {"interaction": "move", "pieces": {}, "place_types": []},
        "goal": {"win": [], "lose": [], "draw": []},
        "turn": {"order": list(order or []), "first": turn.get("first"),
                 "action_points": ap, "rules": []},
        "mechanisms": [],
        "effects": [],
        "ai": dict(ai),
    }


# ══════════════════════════════════════════════════════════════════
# 规范化工具
# ══════════════════════════════════════════════════════════════════
def _norm_condition(ctx: CompileContext, cond: Any, path: str) -> Optional[Dict[str, Any]]:
    if not isinstance(cond, dict) or len(cond) != 1:
        ctx.err("E_PRIMITIVE_UNKNOWN", path,
                "条件必须是单键对象，如 {\"cond.crossed_river\": {}}",
                "把多个条件拆成数组元素，或用 cond.all / cond.any 组合。",
                {"cond.crossed_river": {}})
        return None
    key = next(iter(cond))
    value = cond[key]

    # v2 裸键 → cond.* 统一
    if key in ("not", "and", "or"):
        key = "cond." + ("all" if key == "and" else "any" if key == "or" else "not")
    elif key in C.CONDITION_ALIASES:
        key = C.CONDITION_ALIASES[key]

    if key not in C.CONDITION_PRIMITIVES:
        names = ", ".join(C.CONDITION_PRIMITIVES)
        ctx.err("E_PRIMITIVE_UNKNOWN", f"{path}.{key}",
                f"cond 必须是以下之一: {names}",
                f"把 {key} 改成上列之一；未知 cond 先查 list_primitives('cond')。",
                {"cond.crossed_river": {}})
        return None

    if key in C.LOGICAL_CONDS:
        if isinstance(value, dict) and "conditions" in value:
            items = value.get("conditions")
            if not isinstance(items, list):
                _type_err(ctx, f"{path}.{key}.conditions", items, "条件数组")
                items = []
            out = [{"conditions": []}]
            normalized = []
            for i, sub in enumerate(items):
                nc = _norm_condition(ctx, sub, f"{path}.{key}.conditions[{i}]")
                if nc is not None:
                    normalized.append(nc)
            out[0]["conditions"] = normalized
            return {key: out[0]}
        nc = _norm_condition(ctx, value, f"{path}.{key}")
        return {key: {"conditions": [nc] if nc is not None else []}}

    if not isinstance(value, dict):
        value = {}

    out_params: Dict[str, Any] = {}
    for k, v in value.items():
        if k == "where" and isinstance(v, list):
            out_params["where"] = _norm_conditions(ctx, v, f"{path}.{key}.where")
        elif k == "select" and isinstance(v, dict):
            out_params["select"] = _norm_selector(ctx, v, f"{path}.{key}.select")
        else:
            out_params[k] = v

    if key == "cond.count":
        if "op" not in out_params or out_params["op"] not in C.COUNT_OPS:
            ctx.err("E_COMBINATION_INVALID", f"{path}.cond.count.op",
                    f"op 必须是 {list(C.COUNT_OPS)} 之一",
                    "把 op 改成 '>=' / '<=' / '==' 之一。", {"op": ">=", "value": 1})
        if "value" not in out_params or not _is_num(out_params["value"]):
            ctx.err("E_COMBINATION_INVALID", f"{path}.cond.count.value",
                    "value 必须是数字", "补上 \"value\": 1。", {"value": 1})
    return {key: out_params}


def _norm_conditions(ctx: CompileContext, where: Any, path: str) -> List[Dict[str, Any]]:
    if not isinstance(where, list):
        return []
    out = []
    for i, cond in enumerate(where):
        nc = _norm_condition(ctx, cond, f"{path}[{i}]")
        if nc is not None:
            out.append(nc)
    return out


def _norm_selector(ctx: CompileContext, sel: Any, path: str) -> Dict[str, Any]:
    if not isinstance(sel, dict):
        _type_err(ctx, path, sel, "选择器对象")
        return {}
    stype = sel.get("select")
    if stype is not None and stype not in C.SELECTOR_TYPES:
        ctx.err("E_PRIMITIVE_UNKNOWN", f"{path}.select",
                f"select 必须是 {list(C.SELECTOR_TYPES)} 之一",
                f"把 {stype!r} 改为 pieces / cells / line / player。",
                {"select": "pieces", "where": []})
    out = dict(sel)
    if "where" in out:
        out["where"] = _norm_conditions(ctx, out["where"], f"{path}.where")
    return out


def _canonical_primitive(raw: Any, path: str, ctx: CompileContext,
                         table: Dict[str, Any], aliases: Optional[Dict[str, str]],
                         prefix: str) -> Tuple[Optional[str], Dict[str, Any]]:
    """把 wrapper / kind 两种写法归一到 (kind, params)。"""
    if not isinstance(raw, dict):
        ctx.err("E_PRIMITIVE_UNKNOWN", path, f"原语必须是单键对象或含 kind 的对象（域 {prefix}）",
                "例如 {\"move.jump\": {...}} 或 {\"kind\":\"jump\", ...}。")
        return None, {}
    if "kind" in raw:
        raw_kind = str(raw["kind"])
        params = {k: v for k, v in raw.items() if k != "kind"}
    elif len(raw) == 1:
        raw_kind = next(iter(raw))
        params = raw[raw_kind] if isinstance(raw[raw_kind], dict) else {}
    else:
        raw_kind = ""
        params = {}
    if raw_kind in (aliases or {}):
        raw_kind = aliases[raw_kind]
    elif not raw_kind.startswith(prefix):
        raw_kind = prefix + raw_kind
    if raw_kind not in table:
        ctx.err("E_PRIMITIVE_UNKNOWN", f"{path}.{raw_kind}",
                f"未知原语；{prefix} 可用: {', '.join(sorted(table))}",
                f"把 {raw_kind!r} 改成上列之一；未知原语先 list_primitives('{prefix.rstrip('.')}')。")
        return None, {}
    return raw_kind, params


def _norm_move(ctx: CompileContext, raw: Any, path: str) -> Optional[Dict[str, Any]]:
    kind, params = _canonical_primitive(raw, path, ctx, C.MOVE_PRIMITIVES,
                                        C.MOVE_KIND_ALIASES, "move.")
    if kind is None:
        return None
    spec = C.MOVE_PRIMITIVES[kind]
    _unknown_keys(ctx, params, spec["required"] + spec["optional"], path)
    for key in spec["required"]:
        if key not in params:
            ctx.err("E_SCHEMA_REQUIRED", f"{path}.{kind}.{key}",
                    f"{kind} 缺少必填字段 {key}",
                    f"补上 \"{key}\"。", {key: [1, 0] if key in ("to", "dir") else 1})
    out: Dict[str, Any] = {"kind": kind, "params": dict(params)}
    p = out["params"]
    if "where" in p:
        p["where"] = _norm_conditions(ctx, p["where"], f"{path}.{kind}.where")
    if "when" in p:
        p["when"] = _norm_conditions(ctx, p["when"], f"{path}.{kind}.when")
    if "sym" in p and p["sym"] not in C.SYMS:
        ctx.err("E_PRIMITIVE_UNKNOWN", f"{path}.{kind}.sym",
                f"sym 必须是 {list(C.SYMS)} 之一",
                f"把 {p['sym']!r} 改成上列之一（未知 sym 不可静默忽略）。",
                {"sym": "rotate4"})
    if kind == "move.place_empty" and "type" in p:
        if p["type"] not in ctx.norm["moves"]["pieces"]:
            ctx.err("E_REF_UNRESOLVED", f"{path}.{kind}.type",
                    "place_empty 的 type 必须在 pieces 中定义",
                    f"在 pieces 中定义 {p['type']!r}。")
    return out


def _norm_goal_entry(ctx: CompileContext, raw: Any, path: str) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        _type_err(ctx, path, raw, "目标对象")
        return None
    out: Dict[str, Any] = {}
    for key in ("id", "display", "priority", "for"):
        if key in raw:
            out[key] = raw[key]
    if "id" not in out:
        ctx.err("E_SCHEMA_REQUIRED", f"{path}.id", "目标必须有唯一 id",
                "补上 \"id\": \"five_in_row\"。", {"id": "five_in_row"})
    if "priority" in out and not _is_int(out["priority"]):
        _type_err(ctx, f"{path}.priority", out["priority"], "整数")

    ach = raw.get("achieve")
    if not isinstance(ach, dict):
        ctx.err("E_SCHEMA_REQUIRED", f"{path}.achieve", "目标必须有 achieve 声明",
                "补上 \"achieve\": {\"pattern\": \"consecutive\", \"length\": 5}。")
        return None
    if "pattern" in ach:
        pattern = ach["pattern"]
        allowed = set(C.GOAL_PATTERNS) | {"condition"}
        if pattern not in allowed:
            ctx.err("E_PRIMITIVE_UNKNOWN", f"{path}.achieve.pattern",
                    "pattern 必须是以下之一: " + "|".join(sorted(C.GOAL_PATTERNS)),
                    f"把 {pattern!r} 改为 consecutive，或用 pattern:'custom' + plugin:<name> 走插件目录。",
                    {"pattern": "consecutive", "length": 5,
                     "directions": ["h", "v", "diag1", "diag2"]})
            return None
        params = {k: v for k, v in ach.items() if k != "pattern"}
        norm_ach: Dict[str, Any] = {"pattern": pattern}
        for k, v in params.items():
            if k in ("where", "when"):
                norm_ach[k] = _norm_conditions(ctx, v, f"{path}.achieve.{k}")
            elif k == "select" and isinstance(v, dict):
                norm_ach[k] = _norm_selector(ctx, v, f"{path}.achieve.select")
            elif k == "test":
                norm_ach[k] = _norm_condition(ctx, v, f"{path}.achieve.test")
            else:
                norm_ach[k] = v
        if pattern in C.GOAL_PATTERNS:
            spec = C.GOAL_PATTERNS[pattern]
            for key in spec["required"]:
                if key not in norm_ach:
                    ctx.err("E_SCHEMA_REQUIRED", f"{path}.achieve.{key}",
                            f"pattern {pattern} 缺少必填字段 {key}",
                            f"在 achieve 里补上 \"{key}\"。")
        # §16.4(4) params_schema 编译期最小校验：编译器无 build 根、读不到插件 .py，
        # 故校验「plugin:<id> 引用格式」+ game.json 内联 plugins.<id>.params_schema
        # （若提供）。完整 schema 由 v3/plugin_host.py 在加载点按 PLUGIN_META 强制执行。
        if pattern == "custom":
            plugin_ref = norm_ach.get("plugin")
            if (not isinstance(plugin_ref, str) or not plugin_ref.startswith("plugin:")
                    or len(plugin_ref) <= len("plugin:")):
                ctx.err("E_SCHEMA_TYPE", f"{path}.achieve.plugin",
                        "custom 模式的 plugin 必须是 'plugin:<id>' 字符串",
                        '改成 "plugin":"plugin:five_line_win"。',
                        {"plugin": "plugin:five_line_win"})
            else:
                pid = plugin_ref[len("plugin:"):]
                ctx.plugin_refs.add(pid)
                inline = ctx.game.get("plugins") or {}
                spec = inline.get(pid) if isinstance(inline, dict) else None
                schema = spec.get("params_schema") if isinstance(spec, dict) else None
                if isinstance(schema, dict):
                    for key in (schema.get("required") or []):
                        if key not in norm_ach:
                            ctx.err("E_SCHEMA_REQUIRED", f"{path}.achieve.{key}",
                                    f"插件 {pid} 的 params_schema 要求必填参数 {key}",
                                    f'在 achieve 里补上 "{key}": ...。')
                    props = schema.get("properties") or {}
                    _simple_types = {
                        "string": str, "integer": int, "number": (int, float),
                        "boolean": bool, "object": dict, "array": list,
                    }
                    for key, pspec in (props.items() if isinstance(props, dict) else []):
                        want = _simple_types.get(pspec.get("type")) if isinstance(pspec, dict) else None
                        if key in norm_ach and want and not isinstance(norm_ach[key], want):
                            ctx.err("E_SCHEMA_TYPE", f"{path}.achieve.{key}",
                                    f"插件 {pid} 要求参数 {key} 为 {pspec['type']}",
                                    f'把 "{key}" 改为 {pspec["type"]} 类型。')
        if pattern == "consecutive":
            dirs = norm_ach.get("directions")
            if dirs is not None:
                if not isinstance(dirs, list) or any(d not in C.DIRECTIONS for d in dirs):
                    ctx.err("E_COMBINATION_INVALID", f"{path}.achieve.directions",
                            f"directions 元素必须属于 {list(C.DIRECTIONS)}",
                            "改用 [\"h\",\"v\",\"diag1\",\"diag2\"]。")
            length = norm_ach.get("length")
            if _is_int(length) and length < 2:
                ctx.err("E_COMBINATION_INVALID", f"{path}.achieve.length",
                        "consecutive 的 length 必须 ≥ 2", "改成 5（五子连珠）。")
        out["achieve"] = norm_ach
    elif len(ach) == 1 and next(iter(ach)).startswith("cond."):
        out["achieve"] = {"pattern": "condition",
                          "cond": _norm_condition(ctx, ach, f"{path}.achieve")}
    else:
        ctx.err("E_PRIMITIVE_UNKNOWN", f"{path}.achieve",
                "achieve 必须含 pattern 字段，或是单个 cond.* 条件",
                "补上 \"pattern\": \"consecutive\"。",
                {"pattern": "consecutive", "length": 5})
        return None

    if "test" in raw:
        test = raw["test"]
        if isinstance(test, list):
            out["test"] = _norm_conditions(ctx, test, f"{path}.test")
        else:
            nc = _norm_condition(ctx, test, f"{path}.test")
            out["test"] = [nc] if nc is not None else []
    return out


# ══════════════════════════════════════════════════════════════════
# 阶段 2：原语解析
# ══════════════════════════════════════════════════════════════════
def stage2_primitives(ctx: CompileContext) -> None:
    g, norm = ctx.game, ctx.norm

    # 棋子走法
    for ptype, entry in (g.get("pieces") or {}).items():
        if not isinstance(entry, dict):
            continue
        norm_piece = {
            "labels": dict(entry.get("labels") or {}),
            "attributes": dict(entry.get("attributes") or {}),
            "modifiers": dict(entry.get("modifiers") or {}),
            "moves": [],
        }
        if "value" in entry:
            norm_piece["value"] = entry["value"]
        if "display" in entry:
            norm_piece["display"] = entry["display"]
        for i, raw in enumerate(entry.get("moves") or []):
            nm = _norm_move(ctx, raw, f"pieces.{ptype}.moves[{i}]")
            if nm is not None:
                norm_piece["moves"].append(nm)
                if nm["kind"] == "move.place_empty":
                    pt = nm["params"].get("type") or ptype
                    if pt not in norm["moves"]["place_types"]:
                        norm["moves"]["place_types"].append(pt)
        if any(m["kind"] == "move.place_empty" for m in norm_piece["moves"]):
            norm["moves"]["interaction"] = "place"
        norm["moves"]["pieces"][ptype] = norm_piece

    # 目标
    for section in ("win", "lose", "draw"):
        arr = (g.get("goal") or {}).get(section) or []
        for i, raw in enumerate(arr):
            ne = _norm_goal_entry(ctx, raw, f"goal.{section}[{i}]")
            if ne is not None:
                norm["goal"][section].append(ne)

    # 回合
    turn = g.get("turn") or {}
    ap = turn.get("action_points", 1)
    if isinstance(ap, int):
        norm["turn"]["action_points"] = {"per_turn": ap, "random": None, "allow_zero": False}
    elif isinstance(ap, dict):
        norm["turn"]["action_points"] = dict(ap)
    else:
        norm["turn"]["action_points"] = {"per_turn": 1, "random": None, "allow_zero": False}
    for i, raw in enumerate(turn.get("rules") or []):
        kind, params = _canonical_primitive(raw, f"turn.rules[{i}]", ctx,
                                            C.TURN_PRIMITIVES, None, "turn.")
        if kind is not None:
            norm["turn"]["rules"].append({"kind": kind, "params": params})

    # 机制
    for i, raw in enumerate(g.get("mechanisms") or []):
        kind, params = _canonical_primitive(raw, f"mechanisms[{i}]", ctx,
                                            C.MECHANISM_PRIMITIVES, None, "mech.")
        if kind is None:
            continue
        entry: Dict[str, Any] = {"id": params.get("id") or kind, "kind": kind,
                                 "params": dict(params)}
        norm["mechanisms"].append(entry)
        if kind == "mech.random_steps":
            dist = params.get("distribution") or {}
            sides = params.get("sides") or ([params["side"]] if params.get("side") else norm["turn"]["order"])
            ap_cfg = norm["turn"]["action_points"]
            ap_cfg["random"] = {"min": dist.get("min", 0), "max": dist.get("max", 3)}
            ap_cfg["allow_zero"] = bool(params.get("allow_zero", True))
            ap_cfg["sides"] = sides

    # 效果
    for i, raw in enumerate(g.get("effects") or []):
        epath = f"effects[{i}]"
        if not isinstance(raw, dict):
            _type_err(ctx, epath, raw, "效果对象")
            continue
        event = raw.get("on")
        if event not in C.EFFECT_EVENTS:
            ctx.err("E_PRIMITIVE_UNKNOWN", f"{epath}.on",
                    "on 必须是事件字典之一: " + "|".join(C.EFFECT_EVENTS),
                    f"把 {event!r} 改为 effect.on_capture 等已知事件。",
                    {"on": "effect.on_capture"})
            continue
        entry = {
            "id": raw.get("id") or f"effect_{i}",
            "on": event,
            "when": _norm_conditions(ctx, raw.get("when") or [], f"{epath}.when"),
            "do": [],
        }
        actions = raw.get("do") or []
        if not isinstance(actions, list) or not actions:
            ctx.err("E_SCHEMA_REQUIRED", f"{epath}.do", "效果必须含非空 do 动作数组",
                    "补上 \"do\": [{\"action.emit\": {\"event\": ...}}]。")
        for j, act in enumerate(actions if isinstance(actions, list) else []):
            akind, aparams = _canonical_primitive(act, f"{epath}.do[{j}]", ctx,
                                                  C.ACTION_PRIMITIVES, None, "action.")
            if akind is not None:
                entry["do"].append({"kind": akind, "params": aparams})
                if akind == "action.set_var":
                    ctx.var_writes.add(str(aparams.get("name")))
        norm["effects"].append(entry)

    # 规则层面的变量写入（accumulate 之外的显式写入点）
    for section in ("win", "lose", "draw"):
        for entry in norm["goal"][section]:
            ach = entry.get("achieve") or {}
            if ach.get("pattern") == "accumulate" and ach.get("var"):
                ctx.var_reads.add(str(ach["var"]))


# ══════════════════════════════════════════════════════════════════
# 阶段 3：引用完整性
# ══════════════════════════════════════════════════════════════════
def _walk_refs(ctx: CompileContext, obj: Any, path: str) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            _walk_refs(ctx, v, f"{path}.{k}" if path else str(k))
        return
    if isinstance(obj, list):
        for i, v in enumerate(obj):
            _walk_refs(ctx, v, f"{path}[{i}]")
        return
    if not isinstance(obj, str):
        return

    regions = set(ctx.norm.get("board", {}).get("regions") or {})
    ids = {p.get("id") for p in ctx.norm.get("board", {}).get("setup", [])}
    sides = set(ctx.norm.get("turn", {}).get("order") or [])
    registry = set(ctx.game.get("plugins_registry") or [])

    if obj in C.BUILTIN_REFS or obj in regions or obj in ids or obj in sides:
        return
    if obj.startswith("$region."):
        name = obj[len("$region."):]
        if name in regions or name in C.BUILTIN_REGIONS:
            return
        ctx.err("E_REF_UNRESOLVED", path,
                f"区域 {obj} 未在 board.regions 中定义",
                f"在 board.regions 里定义 {name}，或改用 $palace / $full_board。",
                {"regions": {name: {"rect": [[3, 7], [5, 9]]}}})
        return
    if obj.startswith("$piece."):
        pid = obj[len("$piece."):]
        if pid in ids:
            return
        ctx.err("E_REF_UNRESOLVED", path, f"棋子实例 {obj} 不在 setup.pieces 中",
                f"在 setup.pieces 里加 id 为 {pid} 的实例。")
        return
    if obj.startswith("$side."):
        side = obj[len("$side."):]
        if side in sides:
            return
        ctx.err("E_REF_UNRESOLVED", path, f"阵营 {obj} 不在 turn.order 中",
                f"把 side 改为 {sorted(sides)!r} 之一。")
        return
    if obj.startswith("$var."):
        ctx.var_reads.add(obj[len("$var."):])
        return
    if obj.startswith("$hand."):
        return
    if obj.startswith("plugin:"):
        ctx.plugin_refs.add(obj[len("plugin:"):])
        if obj[len("plugin:"):] not in registry:
            ctx.err("E_PLUGIN_NOT_REGISTERED", path,
                    f"插件 {obj} 未在 plugins_registry 注册",
                    f"在 game.json 顶层 plugins_registry 中登记 {obj[len('plugin:'):]}。")
        return
    if obj.startswith("$"):
        ctx.err("E_REF_UNRESOLVED", path, f"未知引用 {obj}",
                "可用引用: $self / $dest / $board / $side / $opponent / $ally / "
                "$region.<name> / $piece.<id> / $side.<name> / $var.<name>。")


def stage3_references(ctx: CompileContext) -> None:
    norm = ctx.norm
    for key in ("board", "moves", "goal", "turn", "mechanisms", "effects", "ai"):
        _walk_refs(ctx, norm.get(key), key)
    for ip in norm["board"]["setup"]:
        ptype = ip.get("type")
        if ptype not in norm["moves"]["pieces"]:
            ctx.err("E_REF_UNRESOLVED", "setup.pieces[].type",
                    f"棋子类型 {ptype!r} 未在 pieces 中定义",
                    f"在 pieces 下定义 {ptype!r}，或修正实例的 type。",
                    {"type": ptype, "labels": {"red": "兵", "black": "卒"}, "moves": []})
    sides = set(norm["turn"]["order"])
    for ip in norm["board"]["setup"]:
        if ip.get("side") not in sides:
            ctx.err("E_REF_UNRESOLVED", f"setup.pieces[{ip.get('id')}].side",
                    f"阵营 {ip.get('side')!r} 不在 turn.order 中",
                    f"把 side 改为 {sorted(sides)!r} 之一。")
    # board.regions 结构引用（rect/rows/cols/cells）由解释器按约定消费，
    # custom 类型必须有插件注册。
    for name, region in (norm["board"]["regions"] or {}).items():
        if isinstance(region, dict) and region.get("kind") == "custom":
            plugin = region.get("plugin")
            if plugin and plugin not in (ctx.game.get("plugins_registry") or []):
                ctx.err("E_PLUGIN_NOT_REGISTERED", f"board.regions.{name}.plugin",
                        f"插件 {plugin} 未注册",
                        "在顶层 plugins_registry 中登记该插件。")


# ══════════════════════════════════════════════════════════════════
# 阶段 4：组合合法性
# ══════════════════════════════════════════════════════════════════
def stage4_combinations(ctx: CompileContext) -> None:
    norm = ctx.norm
    for ptype, entry in norm["moves"]["pieces"].items():
        for i, mv in enumerate(entry["moves"]):
            kind, p = mv["kind"], mv["params"]
            base = f"pieces.{ptype}.moves[{i}].{kind}"
            if kind == "move.jump":
                to = p.get("to")
                if isinstance(to, dict):
                    if to.get("mode") != "region" or "region" not in to:
                        ctx.err("E_COMBINATION_INVALID", f"{base}.to",
                                "jump.to 的对象写法必须是 {\"mode\":\"region\",\"region\":...}",
                                "改成 {\"mode\":\"region\",\"region\":\"$region.palace_red\"} 或 [dx,dy]。")
                    elif p.get("sym", "none") != "none":
                        ctx.err("E_COMBINATION_INVALID", f"{base}.sym",
                                "区域跳跃不能与 sym 组合",
                                "把 sym 设为 none，或改用普通 [dx,dy] 跳跃。")
                elif not _is_pair(to):
                    ctx.err("E_COMBINATION_INVALID", f"{base}.to",
                            "jump.to 必须是 [dx,dy] 或区域对象",
                            "改成 \"to\": [1,2]。", {"to": [1, 2]})
                block = p.get("block") or []
                if not isinstance(block, list) or any(not _is_pair(b) for b in block):
                    ctx.err("E_COMBINATION_INVALID", f"{base}.block",
                            "jump.block 必须是偏移对数组",
                            "改成 \"block\": [[1,1]]。")
                if p.get("land", "any") not in ("any", "empty", "enemy"):
                    ctx.err("E_COMBINATION_INVALID", f"{base}.land",
                            "land 必须是 any / empty / enemy",
                            "把 land 改为 any。")
            elif kind == "move.ray":
                if not _is_pair(p.get("dir")):
                    ctx.err("E_COMBINATION_INVALID", f"{base}.dir",
                            "ray.dir 必须是 [dx,dy] 且非 [0,0]",
                            "改成 \"dir\": [1,0]。")
                elif p["dir"] == [0, 0]:
                    ctx.err("E_COMBINATION_INVALID", f"{base}.dir",
                            "ray.dir 不能是 [0,0]", "改成方向向量 [1,0]。")
                mx = p.get("max", -1)
                if not _is_int(mx) or mx == 0 or mx < -1:
                    ctx.err("E_COMBINATION_INVALID", f"{base}.max",
                            "ray.max 必须是 -1（无限）或正整数",
                            "改成 -1 或 8。")
                screens = p.get("screens", 0)
                if not _is_int(screens) or screens < 0:
                    ctx.err("E_COMBINATION_INVALID", f"{base}.screens",
                            "ray.screens 必须是非负整数", "改成 0 或 1。")
                if isinstance(screens, int) and screens > 0 and p.get("land", "any") == "empty":
                    ctx.err("E_COMBINATION_INVALID", f"{base}.land",
                            "screens>0 与 land:'empty' 组合无意义（炮架之后应吃子）",
                            "把 land 改为 enemy（炮翻山吃），或把 screens 改为 0。",
                            {"screens": 1, "land": "enemy"})
            elif kind == "move.forward":
                steps = p.get("steps")
                if not _is_int(steps) or steps < 1:
                    ctx.err("E_COMBINATION_INVALID", f"{base}.steps",
                            "forward.steps 必须是正整数", "改成 1。")
                if p.get("sym", "none") != "none":
                    ctx.err("E_COMBINATION_INVALID", f"{base}.sym",
                            "move.forward 按阵营定向，不能叠加 sym",
                            "删除 sym 字段。")
            elif kind == "move.pattern":
                offs = p.get("offsets")
                if not isinstance(offs, list) or any(not _is_pair(o) for o in offs):
                    ctx.err("E_COMBINATION_INVALID", f"{base}.offsets",
                            "pattern.offsets 必须是偏移对数组",
                            "改成 \"offsets\": [[1,0],[0,1]]。")
            elif kind == "move.teleport":
                if not p.get("to_region"):
                    ctx.err("E_COMBINATION_INVALID", f"{base}.to_region",
                            "teleport 必须有 to_region",
                            "改成 \"to_region\": \"$region.palace_red\"。")

    # 目标必填参数在阶段 2 已校验；这里检查跨字段组合
    for section in ("win", "lose", "draw"):
        for i, entry in enumerate(norm["goal"][section]):
            ach = entry.get("achieve") or {}
            pat = ach.get("pattern")
            base = f"goal.{section}[{i}].achieve"
            if pat == "accumulate":
                if ach.get("op") not in C.COUNT_OPS:
                    ctx.err("E_COMBINATION_INVALID", f"{base}.op",
                            f"accumulate.op 必须是 {list(C.COUNT_OPS)} 之一",
                            "改成 \">=\"。")
            if pat == "eliminate" and not (ach.get("select") or ach.get("of_type") or ach.get("type")):
                ctx.err("E_COMBINATION_INVALID", base,
                        "eliminate 需要 select / of_type / type 至少一项",
                        "补上 select 选择器或 of_type: \"general\"。")

    # 行动点组合
    ap = norm["turn"]["action_points"]
    per = ap.get("per_turn", 1)
    if not _is_int(per) or per < 0:
        ctx.err("E_COMBINATION_INVALID", "turn.action_points.per_turn",
                "per_turn 必须是非负整数", "改成 1。")
    rnd = ap.get("random")
    if rnd is not None:
        if not isinstance(rnd, dict) or not _is_int(rnd.get("min")) or not _is_int(rnd.get("max")):
            ctx.err("E_COMBINATION_INVALID", "turn.action_points.random",
                    "random 必须是 {\"min\":int,\"max\":int}",
                    "改成 {\"min\":0,\"max\":3}。")

    # 效果动作组合
    for i, eff in enumerate(norm["effects"]):
        for j, act in enumerate(eff["do"]):
            kind, p = act["kind"], act["params"]
            base = f"effects[{i}].do[{j}].{kind}"
            if kind == "action.apply_mech" and p.get("mech") not in C.MECHANISM_PRIMITIVES:
                ctx.err("E_COMBINATION_INVALID", f"{base}.mech",
                        f"mech 必须是 {list(C.MECHANISM_PRIMITIVES)} 之一",
                        "改为 mech.freeze 等已知机制。")
            if kind == "action.spawn" and p.get("type") not in norm["moves"]["pieces"]:
                ctx.err("E_REF_UNRESOLVED", f"{base}.type",
                        f"spawn 的 type {p.get('type')!r} 未在 pieces 定义",
                        "在 pieces 下定义该棋子类型。")


# ══════════════════════════════════════════════════════════════════
# 阶段 5：语义静态检查
# ══════════════════════════════════════════════════════════════════
def stage5_semantics(ctx: CompileContext) -> None:
    norm = ctx.norm
    width, height = norm["board"]["width"], norm["board"]["height"]

    seen_ids: Set[str] = set()
    seen_pos: Set[Tuple[int, int]] = set()
    for i, ip in enumerate(norm["board"]["setup"]):
        pid = ip.get("id")
        if pid in seen_ids:
            ctx.err("E_SEMANTIC_INVALID", f"setup.pieces[{i}].id",
                    f"棋子 id {pid!r} 重复", "给每枚棋子唯一 id。")
        seen_ids.add(pid)
        pos = ip.get("position")
        if _is_pair(pos):
            if not (0 <= pos[0] < width and 0 <= pos[1] < height):
                ctx.err("E_SEMANTIC_INVALID", f"setup.pieces[{i}].position",
                        f"坐标 {pos} 超出棋盘 {width}x{height}",
                        "把坐标改到棋盘范围内。")
            if tuple(pos) in seen_pos:
                ctx.err("E_SEMANTIC_INVALID", f"setup.pieces[{i}].position",
                        f"坐标 {pos} 与另一枚棋子重叠",
                        "把其中一枚棋子移到空格。")
            seen_pos.add(tuple(pos))

    if not norm["goal"]["win"]:
        ctx.err("E_SEMANTIC_INVALID", "goal.win",
                "必须至少声明一个 win 目标",
                "补上 {\"id\":\"five_in_row\",\"achieve\":{...}}。")

    goal_ids: Set[str] = set()
    for section in ("win", "lose", "draw"):
        for entry in norm["goal"][section]:
            gid = entry.get("id")
            if gid in goal_ids:
                ctx.err("E_SEMANTIC_INVALID", f"goal.{section}[].id",
                        f"目标 id {gid!r} 重复", "给每个目标唯一 id。")
            goal_ids.add(gid)

    # 变量必须先写后读
    for var in sorted(ctx.var_reads - ctx.var_writes):
        ctx.err("E_VAR_UNINITIALIZED", f"$var.{var}",
                f"变量 {var!r} 被读取但没有任何写入点",
                "用 effect 的 action.set_var 写入该变量，或删除对该变量的引用。",
                {"action.set_var": {"name": var, "op": "=", "value": 0}})

    # 效果循环触发：on.event → emit(event) 形成环
    graph: Dict[str, List[str]] = {}
    for i, eff in enumerate(norm["effects"]):
        event = eff["on"]
        graph.setdefault(event, [])
        for act in eff["do"]:
            if act["kind"] == "action.emit":
                graph[event].append(act["params"].get("event"))

    visiting: Set[str] = set()
    visited: Set[str] = set()
    cycle: List[str] = []

    def dfs(node: str, stack: List[str]) -> bool:
        if node in visiting:
            cycle.extend(stack + [node])
            return True
        if node in visited:
            return False
        visiting.add(node)
        for nxt in graph.get(node, []):
            if dfs(nxt, stack + [node]):
                return True
        visiting.discard(node)
        visited.add(node)
        return False

    for ev in graph:
        if dfs(ev, []):
            ctx.err("E_CIRCULAR_EFFECT", f"effects[].on={cycle[0] if cycle else ev}",
                    "效果事件存在循环触发（无终止条件）",
                    "删除 action.emit 自触发，或给效果加 when 条件作为终止闸门。")
            break

    # 非致命提示：多个 win 目标同优先级
    prios: Dict[int, int] = {}
    for entry in norm["goal"]["win"]:
        pr = entry.get("priority", 99)
        prios[pr] = prios.get(pr, 0) + 1
    for pr, cnt in prios.items():
        if cnt > 1:
            ctx.warn("W_GOAL_PRIORITY_TIE", "goal.win",
                     f"有 {cnt} 个 win 目标优先级同为 {pr}；同时达成按声明顺序取第一个。")


__all__ = ["CompileContext", "stage1_schema", "stage2_primitives",
           "stage3_references", "stage4_combinations", "stage5_semantics"]
