"""胜负 / 目标 DSL 解释器：9 类内置 pattern + cond.count 桥 + $achieve 引用。

"象棋→五子棋只改 goal"的落地处：胜负逻辑在这里是数据求值，不是 Python 分支。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

from .context import Context, compare


class GoalEvaluator:
    def __init__(self, vm: Any):
        self.vm = vm

    def evaluate(self, state: Dict[str, Any], actor: Optional[str],
                 only: Optional[Set[str]] = None, include_draw: bool = True) -> Optional[dict]:
        """按 win → lose → draw、优先级升序返回首个达成的目标。"""
        candidates: List[Tuple[int, int, int, dict]] = []
        order = 0
        for section in ("win", "lose", "draw"):
            if section == "draw" and not include_draw:
                continue
            for entry in self.vm.goal.get(section) or []:
                order += 1
                ach = entry.get("achieve") or {}
                pattern = ach.get("pattern")
                if only is not None and pattern not in only:
                    continue
                ctx = Context(self.vm, state, side=actor, actor=actor)
                hit, selection = self.achieve(ach, state, actor, ctx)
                if not hit:
                    continue
                ctx.selection = selection
                if entry.get("test"):
                    if not ctx.eval_conditions(entry["test"]):
                        continue
                try:
                    priority = int(entry.get("priority", 99))
                except (TypeError, ValueError):
                    priority = 99
                rank = 0 if section == "win" else (1 if section == "lose" else 2)
                candidates.append((rank, priority, order, {
                    "state": "ended",
                    "winner": None if section == "draw" else self.winner(entry, ach, state, actor),
                    "win_condition": entry.get("id") or pattern,
                    "section": section,
                    "priority": priority,
                    "pattern": pattern,
                }))
        if not candidates:
            return None
        candidates.sort(key=lambda c: c[:3])
        return candidates[0][3]

    # ── 模式求值 ───────────────────────────────────────────────────
    def achieve(self, ach: dict, state: dict, actor: Optional[str],
                ctx: Context) -> Tuple[bool, list]:
        pattern = ach.get("pattern")
        other = self.vm.other

        if pattern == "eliminate":
            selector = dict(ach.get("select") or {
                "select": "pieces",
                "where": [{"cond.is_type": {"type": ach.get("type") or ach.get("of_type")}}],
            })
            side = ctx.resolve_side(ach.get("of_side", "$opponent"))
            if side and "of_side" not in selector:
                selector["of_side"] = side
            selected = ctx.select(selector)
            return (len(selected) == 0), selected

        if pattern in ("checkmate", "stalemate"):
            side = ctx.resolve_side(ach.get("side", "$opponent"))
            if not side:
                return False, []
            vm = self.vm
            hit = vm.is_checkmate(side, state) if pattern == "checkmate" else vm.is_stalemate(side, state)
            return hit, []

        if pattern == "consecutive":
            side = ctx.resolve_side(ach.get("of_side") or ach.get("for") or "$side")
            lines = self.vm.find_consecutive_lines(
                state, side or actor,
                int(ach.get("length", 5)),
                ach.get("directions") or ["h", "v", "diag1", "diag2"],
                ach.get("of_type"),
            )
            return (len(lines) >= 1), lines

        if pattern == "occupied":
            side = ctx.resolve_side(ach.get("of_side") or "$side")
            cells = ctx.region_cells(ach.get("region"))
            if not cells:
                return False, []
            occupied = [p for p in state.get("pieces", [])
                        if p.get("is_alive", True) and p.get("side") == side
                        and tuple(p["position"]) in cells]
            return len(occupied) >= len(cells), occupied

        if pattern == "reach_cell":
            side = ctx.resolve_side(ach.get("of_side") or "$side")
            cells = ctx.region_cells(ach.get("region"))
            if not cells:
                return False, []
            reached = [p for p in state.get("pieces", [])
                       if p.get("is_alive", True) and p.get("side") == side
                       and tuple(p["position"]) in cells]
            return bool(reached), reached

        if pattern == "accumulate":
            name = ach.get("var")
            value = (state.get("variables") or {}).get(name, 0)
            return compare(value, ach.get("op", ">="), ach.get("value", 1)), []

        if pattern == "survive":
            turns = int(state.get("turn_number") or 0)
            return compare(turns, ">=", int(ach.get("turns", 1))), []

        if pattern == "condition":
            return ctx.eval_conditions([ach.get("cond")] if ach.get("cond") else []), []

        if pattern == "custom":
            return bool(self.vm.eval_plugin(ach.get("plugin"), ach, ctx)), []

        return False, []

    # ── 归属 ───────────────────────────────────────────────────────
    def winner(self, entry: dict, ach: dict, state: dict,
               actor: Optional[str]) -> Optional[str]:
        other = self.vm.other
        field = entry.get("for")
        ctx = Context(self.vm, state, side=actor, actor=actor)
        if field in (None, "", "$side", "$self", "$actor", "$any"):
            pattern = ach.get("pattern")
            if pattern in ("checkmate", "stalemate"):
                target = ctx.resolve_side(ach.get("side", "$opponent"))
                return other(target) if target else actor
            if pattern == "eliminate":
                target = ctx.resolve_side(ach.get("of_side", "$opponent"))
                return other(target) if target else actor
            return actor
        if field == "$opponent":
            return other(actor) if actor else None
        return field if field in self.vm.sides else actor


__all__ = ["GoalEvaluator"]
