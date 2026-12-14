"""v3 共享基座：$ref 解析 / 命名区域 / 条件表达式 / 选择器。

走法、胜负、效果三处共用这一套组合子——这是"象棋→五子棋只改 goal"的前提。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

Cell = Tuple[int, int]


class Context:
    """一次求值上下文：当前棋子、目标格、行动方、目标选择结果。"""

    def __init__(self, vm: Any, state: Dict[str, Any], piece: Optional[dict] = None,
                 dest: Optional[Sequence[int]] = None, side: Optional[str] = None,
                 actor: Optional[str] = None, selection: Optional[list] = None,
                 captured: Optional[dict] = None):
        self.vm = vm
        self.state = state
        self.piece = piece
        self.dest = list(dest) if dest is not None else None
        self.side = side or (piece or {}).get("side")
        self.actor = actor or side or self.side
        self.selection = selection
        self.captured = captured

    # ── 引用 ───────────────────────────────────────────────────────
    def resolve_side(self, ref: Any) -> Optional[str]:
        sides = self.vm.sides
        other = self.vm.other
        if ref in (None, "", "$side", "$self", "$ally", "$actor"):
            return self.actor
        if ref == "$opponent":
            return other(self.actor) if self.actor else None
        if ref == "$any":
            return None
        if isinstance(ref, str) and ref.startswith("$side."):
            return ref[len("$side."):]
        return ref if isinstance(ref, str) else None

    def resolve_pos(self, ref: Any, default: str = "$dest") -> Optional[List[int]]:
        name = default
        if isinstance(ref, dict):
            name = ref.get("pos", default)
        elif isinstance(ref, str):
            name = ref
        if name == "$self":
            return list(self.piece["position"]) if self.piece else None
        if name == "$dest":
            return list(self.dest) if self.dest is not None else None
        if isinstance(name, (list, tuple)) and len(name) == 2:
            return list(name)
        return None

    # ── 区域 ───────────────────────────────────────────────────────
    def region_cells(self, region_ref: Any, side: Optional[str] = None) -> Optional[Set[Cell]]:
        """返回区域内格子集；None 表示全盘。"""
        width, height = self.vm.width, self.vm.height
        side = side or self.side or (self.actor if self.vm.sides else None)
        if region_ref in (None, "", "$full_board", "$board"):
            return None
        if region_ref == "$palace":
            palaces = self.vm.palaces
            cfg = palaces.get(side) or {}
            rect = cfg.get("rect") if isinstance(cfg, dict) else None
            if not rect and isinstance(cfg, dict):
                tl, br = cfg.get("top_left"), cfg.get("bottom_right")
                rect = [tl, br] if tl and br else None
            if rect and len(rect) == 2:
                (x1, y1), (x2, y2) = rect
                return {(x, y) for x in range(min(x1, x2), max(x1, x2) + 1)
                        for y in range(min(y1, y2), max(y1, y2) + 1)}
            # 缺省九宫（标准象棋几何）
            if side == self.vm.sides[0]:
                return {(x, y) for x in range(3, 6) for y in range(7, 10)}
            return {(x, y) for x in range(3, 6) for y in range(0, 3)}
        if region_ref == "$river":
            river = self.vm.board.get("river") or {}
            rows = river.get("between_rows") or [4, 5]
            return {(x, y) for x in range(width) for y in range(rows[0], rows[1] + 1)}

        name = region_ref
        if isinstance(name, str) and name.startswith("$region."):
            name = name[len("$region."):]
        region = (self.vm.regions or {}).get(name) or {}
        if not isinstance(region, dict):
            return None
        cells: Set[Cell] = set()
        if "rect" in region:
            (x1, y1), (x2, y2) = region["rect"]
            cells |= {(x, y) for x in range(min(x1, x2), max(x1, x2) + 1)
                      for y in range(min(y1, y2), max(y1, y2) + 1)}
        if "rows" in region:
            rows = region["rows"]
            lo, hi = (rows[0], rows[1]) if isinstance(rows, (list, tuple)) and len(rows) == 2 else (rows, rows)
            cells |= {(x, y) for x in range(width) for y in range(lo, hi + 1)}
        if "cols" in region:
            cols = region["cols"]
            lo, hi = (cols[0], cols[1]) if isinstance(cols, (list, tuple)) and len(cols) == 2 else (cols, cols)
            cells |= {(x, y) for x in range(lo, hi + 1) for y in range(height)}
        if "cells" in region:
            cells |= {tuple(c) for c in region["cells"] if len(c) == 2}
        # v2 形状 x_range / y_range
        if "x_range" in region:
            x1, x2 = region["x_range"]
            cells = {c for c in (cells or {(x, y) for x in range(width) for y in range(height)})
                     if x1 <= c[0] <= x2}
        if "y_range" in region:
            y1, y2 = region["y_range"]
            base = cells or {(x, y) for x in range(width) for y in range(height)}
            cells = {c for c in base if y1 <= c[1] <= y2}
        return cells or None

    def in_region(self, pos: Optional[Sequence[int]], region_ref: Any,
                  side: Optional[str] = None) -> bool:
        if pos is None:
            return False
        cells = self.region_cells(region_ref, side)
        if cells is None:
            return True
        return (int(pos[0]), int(pos[1])) in cells

    # ── 河界 ───────────────────────────────────────────────────────
    @property
    def river_line(self) -> int:
        return self.vm.river_line

    def crossed_river(self, y: int, side: Optional[str]) -> bool:
        side = side or self.side
        return y < self.river_line if side == self.vm.sides[0] else y >= self.river_line

    def own_side(self, y: int, side: Optional[str]) -> bool:
        return not self.crossed_river(y, side)

    # ── 条件表达式 ─────────────────────────────────────────────────
    def eval_condition(self, cond: Any) -> bool:
        if not isinstance(cond, dict) or len(cond) != 1:
            return True
        key = next(iter(cond))
        p = cond[key] if isinstance(cond[key], dict) else {}
        if not key.startswith("cond."):
            key = "cond." + key

        if key in ("cond.all", "cond.not", "cond.any"):
            subs = p.get("conditions") or []
            if key == "cond.all":
                return all(self.eval_condition(c) for c in subs)
            if key == "cond.any":
                return any(self.eval_condition(c) for c in subs)
            return not all(self.eval_condition(c) for c in subs)

        if key == "cond.in_region":
            pos = self.resolve_pos(p, "$dest")
            return self.in_region(pos, p.get("region", "$palace"),
                                  self.resolve_side(p.get("side")) if p.get("side") else None)
        if key == "cond.crossed_river":
            pos = self.resolve_pos(p, "$dest")
            return bool(pos) and self.crossed_river(pos[1], self.resolve_side(p.get("side")))
        if key == "cond.same_side":
            pos = self.resolve_pos(p, "$dest")
            return bool(pos) and self.own_side(pos[1], self.resolve_side(p.get("side")))
        if key in ("cond.at_row", "cond.at_col"):
            pos = self.resolve_pos(p, "$dest")
            if not pos:
                return False
            idx = 1 if key == "cond.at_row" else 0
            target = p.get("value", p.get("row" if idx else "col", -1))
            return pos[idx] == target
        if key == "cond.is_type":
            t = self.vm.resolve(p.get("type"), self)
            if t in (None, "$any"):
                return True
            return bool(self.piece) and self.piece.get("type") == t
        if key == "cond.is_alive":
            return bool(self.piece) and self.piece.get("is_alive", True)
        if key == "cond.in_check":
            side = self.resolve_side(p.get("side")) or self.actor
            return self.vm.is_in_check(side, self.state)
        if key == "cond.board_full":
            return all(self.vm.piece_at(self.state, [x, y]) is not None
                       for x in range(self.vm.width) for y in range(self.vm.height))
        if key == "cond.count":
            selected = self.select(p.get("select")) if isinstance(p.get("select"), dict) else (
                self.selection if p.get("select") == "$achieve" else [])
            if selected is None:
                selected = []
            count = len(selected)
            value = p.get("value", 0)
            op = p.get("op", ">=")
            return {
                ">=": count >= value, "<=": count <= value,
                "==": count == value, "=": count == value,
                ">": count > value, "<": count < value,
            }.get(op, False)
        if key == "cond.custom":
            return self.vm.eval_plugin(p.get("plugin"), p, self)
        return True

    def eval_conditions(self, conditions: Optional[Iterable[Any]]) -> bool:
        return all(self.eval_condition(c) for c in (conditions or []))

    # ── 选择器 ─────────────────────────────────────────────────────
    def select(self, spec: Any) -> list:
        if spec is None:
            return []
        if isinstance(spec, str):
            if spec == "$achieve":
                return list(self.selection or [])
            return []
        if not isinstance(spec, dict):
            return []
        stype = spec.get("select") or "pieces"
        cells = self.region_cells(spec.get("from"))
        limit = spec.get("limit")
        out: list = []

        if stype == "pieces":
            of_type = self.vm.resolve(spec.get("of_type"), self)
            of_side = self.resolve_side(spec.get("of_side") if "of_side" in spec else spec.get("side"))
            for p in self.state.get("pieces", []):
                if not p.get("is_alive", True):
                    continue
                if of_type not in (None, "$any") and p.get("type") != of_type:
                    continue
                if of_side not in (None, "$any") and p.get("side") != of_side:
                    continue
                if cells is not None and tuple(p["position"]) not in cells:
                    continue
                sub = Context(self.vm, self.state, piece=p, dest=p["position"],
                              side=p.get("side"), actor=self.actor)
                if sub.eval_conditions(spec.get("where")):
                    out.append(p)
        elif stype == "cells":
            all_cells = cells or {(x, y) for x in range(self.vm.width)
                                  for y in range(self.vm.height)}
            for cell in sorted(all_cells):
                sub = Context(self.vm, self.state, dest=list(cell), side=self.side, actor=self.actor)
                if sub.eval_conditions(spec.get("where")):
                    out.append(list(cell))
        elif stype == "line":
            side = self.resolve_side(spec.get("of_side") or spec.get("side")) or self.actor
            out = self.vm.find_consecutive_lines(
                self.state, side,
                int(spec.get("length", 1)),
                spec.get("directions") or ["h", "v", "diag1", "diag2"],
                self.vm.resolve(spec.get("of_type"), self) if spec.get("of_type") else None,
            )
            if cells is not None:
                out = [line for line in out if all(tuple(p["position"]) in cells for p in line)]
        elif stype == "player":
            out = list(spec.get("of_side") and [spec["of_side"]] or self.vm.sides)
        if limit is not None:
            try:
                out = out[:max(0, int(limit))]
            except (TypeError, ValueError):
                pass
        return out


def compare(count: int, op: str, value: Any) -> bool:
    return {
        ">=": count >= value, "<=": count <= value,
        "==": count == value, "=": count == value,
        ">": count > value, "<": count < value,
    }.get(op, False)


__all__ = ["Context", "compare", "Cell"]
