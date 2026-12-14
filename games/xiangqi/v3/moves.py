"""走法解释器：复用 v2 已验证的 jump/ray/sym/where/炮架/射程语义。

新增：move.forward（按阵营定向）、move.place_empty（落子）、
      move.pattern、move.teleport。送将禁手与飞将由 mechanisms 声明驱动。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .context import Context


class MoveInterpreter:
    def __init__(self, vm: Any):
        self.vm = vm

    # ── 棋子查询 ───────────────────────────────────────────────────
    @staticmethod
    def piece_at(state: Dict[str, Any], pos: Sequence[int]) -> Optional[dict]:
        for p in state.get("pieces", []):
            if p.get("is_alive", True) and tuple(p.get("position") or ()) == (pos[0], pos[1]):
                return p
        return None

    def _get_piece_at(self, pos, state):
        return self.piece_at(state, pos)

    def in_bounds(self, x: int, y: int) -> bool:
        return 0 <= x < self.vm.width and 0 <= y < self.vm.height

    def definitions(self, piece: dict) -> List[dict]:
        entry = self.vm.move_defs.get(piece.get("type")) or {}
        return entry.get("moves") or []

    # ── 修饰器 ─────────────────────────────────────────────────────
    def resolve_modifiers(self, piece: dict) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        entry = self.vm.move_defs.get(piece.get("type")) or {}
        out.update(entry.get("attributes") or {})
        out.update(entry.get("modifiers") or {})
        inst = piece.get("custom_properties") or {}
        for attr in ("can_capture", "eatable", "invulnerable"):
            if attr in entry:
                out[attr] = entry[attr]
            if attr in piece and piece[attr] is not None:
                out[attr] = piece[attr]
            elif attr in inst:
                out[attr] = inst[attr]
        return out

    def is_target_eatable(self, target: dict) -> bool:
        mods = self.resolve_modifiers(target)
        if mods.get("eatable", True) is False:
            return False
        if mods.get("invulnerable", False) is True:
            return False
        return True

    def is_invulnerable(self, target: dict) -> bool:
        return not self.is_target_eatable(target)

    def _restrict_captures(self, piece: dict, state: dict,
                           moves: List[List[int]]) -> List[List[int]]:
        can_capture = self.resolve_modifiers(piece).get("can_capture", True)
        out = []
        for m in moves:
            target = self.piece_at(state, m)
            if target is not None and target.get("side") != piece.get("side"):
                if not can_capture or not self.is_target_eatable(target):
                    continue
            out.append(m)
        return out

    # ── 对称展开（与 v2 _expand_symmetry 语义完全一致）─────────────
    @staticmethod
    def _dedup(vecs):
        out = []
        for v in vecs:
            if v not in out:
                out.append(v)
        return out

    @staticmethod
    def _rot(v, dx, dy):
        return [v[0] * dx - v[1] * dy, v[0] * dy + v[1] * dx]

    @classmethod
    def _orbit4(cls, v):
        return cls._dedup([[v[0], v[1]], cls._rot(v, 0, 1),
                           cls._rot(v, -1, 0), cls._rot(v, 0, -1)])

    @classmethod
    def _orbit8(cls, v):
        x, y = v
        if x == 0 and y == 0:
            return [[0, 0]]
        if x == 0 or y == 0:
            a = abs(x) + abs(y)
            return cls._dedup([[a, 0], [a, a], [0, a], [-a, a],
                               [-a, 0], [-a, -a], [0, -a], [a, -a]])
        if abs(x) == abs(y):
            a = abs(x)
            return cls._dedup([[a, a], [a, 0], [a, -a], [0, -a],
                               [-a, -a], [-a, 0], [-a, a], [0, a]])
        return cls._dedup([[x, y], cls._rot(v, 0, 1), cls._rot(v, -1, 0),
                           cls._rot(v, 0, -1), [y, x], [-x, y], [-y, -x], [x, -y]])

    @staticmethod
    def _rot_for(base, target):
        for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            if [base[0] * dx - base[1] * dy, base[0] * dy + base[1] * dx] == target:
                return (dx, dy)
        return (1, 0)

    @classmethod
    def _apply_rot(cls, v, m):
        return cls._rot(v, m[0], m[1])

    def expand_sym(self, mv: dict) -> List[dict]:
        kind = mv.get("kind")
        p = mv.get("params") or {}
        # 规范化形式的 sym 在 params 内；同时兼容老式顶层写法
        sym = str(p.get("sym", mv.get("sym", "none")) or "none").strip().lower()
        if sym in ("", "none"):
            return [dict(mv)]

        # move.pattern 展开为若干 jump
        if kind == "move.pattern":
            out = []
            for offset in mv.get("params", {}).get("offsets") or []:
                base = {k: v for k, v in mv["params"].items() if k != "offsets"}
                base["to"] = list(offset)
                base["kind"] = "move.jump"
                out.extend(self.expand_sym(base))
            return out

        if kind not in ("move.jump", "move.ray"):
            return [dict(mv)]

        key = "to" if kind == "move.jump" else "dir"
        vec = p.get(key) or [1, 0]
        if isinstance(vec, dict):
            return [dict(mv)]
        block = p.get("block") or []

        def emit(direction):
            q = dict(p)
            q[key] = list(direction)
            if kind == "move.jump":
                m = self._rot_for(vec, direction)
                q["block"] = [self._apply_rot(b, m) for b in block]
            return {"kind": kind, "params": q}

        out: List[dict] = []
        if sym == "rotate4":
            out = [emit(d) for d in self._orbit4(vec)]
        elif sym == "rotate4_mirror":
            for d in self._orbit4(vec):
                out.append(emit(d))
                if kind == "move.jump":
                    q = dict(emit(d)["params"])
                    q["to"] = [d[0], -d[1]]
                    q["block"] = [[b[0], -b[1]] for b in q.get("block", [])]
                    out.append({"kind": kind, "params": q})
                else:
                    q = dict(emit(d)["params"])
                    q["dir"] = [d[0], -d[1]]
                    out.append({"kind": kind, "params": q})
        elif sym == "rotate8":
            out = [emit(d) for d in self._orbit8(vec)]
        elif sym == "mirror_x":
            out = [emit(vec), emit([-vec[0], vec[1]])]
        elif sym == "mirror_y":
            out = [emit(vec), emit([vec[0], -vec[1]])]
        elif sym == "mirror":
            out = [emit(vec), emit([-vec[0], vec[1]]),
                   emit([vec[0], -vec[1]]), emit([-vec[0], -vec[1]])]
        return out

    # ── 候选落点 ───────────────────────────────────────────────────
    def get_valid_moves(self, piece: dict, board_state: dict) -> List[List[int]]:
        if not piece.get("type"):
            return []
        all_moves: List[List[int]] = []
        for mv in self.definitions(piece):
            for expanded in self.expand_sym(mv):
                all_moves.extend(self._execute(expanded, piece, board_state))
        all_moves = self._restrict_captures(piece, board_state, all_moves)
        seen: Set[Tuple[int, int]] = set()
        out = []
        for m in all_moves:
            t = (m[0], m[1])
            if t not in seen:
                seen.add(t)
                out.append(list(m))
        return out

    def get_legal_moves(self, piece: dict, board_state: dict) -> List[List[int]]:
        """合法着法 = 候选着法 + 送将禁手过滤（由机制声明驱动）。"""
        moves = self.get_valid_moves(piece, board_state)
        if not self.vm.self_check_guard:
            return moves
        side = piece.get("side")
        if not any(p.get("is_alive", True) and p.get("side") == side
                   and p.get("type") in self.vm.king_types
                   for p in board_state.get("pieces", [])):
            return moves
        return [m for m in moves if self._move_keeps_king_safe(piece, board_state, m)]

    def _move_keeps_king_safe(self, piece: dict, state: dict, mv: List[int]) -> bool:
        old = piece["position"]
        piece["position"] = list(mv)
        captured = None
        for q in state.get("pieces", []):
            if q is not piece and q.get("is_alive", True) and tuple(q["position"]) == (mv[0], mv[1]):
                captured = q
                if not self.is_invulnerable(q):
                    q["is_alive"] = False
                break
        try:
            return not self.is_in_check(piece.get("side"), state)
        finally:
            piece["position"] = old
            if captured is not None:
                captured["is_alive"] = True

    def _execute(self, mv: dict, piece: dict, state: dict) -> List[List[int]]:
        kind = mv.get("kind")
        p = mv.get("params") or {}
        ctx = Context(self.vm, state, piece=piece, dest=None, side=piece.get("side"))
        if kind == "move.jump":
            return self._jump(p, piece, state, ctx)
        if kind == "move.ray":
            return self._ray(p, piece, state, ctx)
        if kind == "move.forward":
            return self._forward(p, piece, state, ctx)
        if kind == "move.teleport":
            return self._region_jump(p.get("to_region"), piece, state, ctx)
        if kind == "move.place_empty":
            return self.place_empty_targets(state)
        return []

    def _land_ok(self, land: str, target: Optional[dict], side: Optional[str]) -> bool:
        if land == "empty":
            return target is None
        if land == "enemy":
            return target is not None and target.get("side") != side
        return not (target is not None and target.get("side") == side)

    @staticmethod
    def _conds(p: dict) -> list:
        """手册 9.4 用 when、v2 用 where；两者都参与落点过滤。"""
        return list(p.get("where") or []) + list(p.get("when") or [])

    def _jump(self, p: dict, piece: dict, state: dict, ctx: Context) -> List[List[int]]:
        to = p.get("to")
        if isinstance(to, dict) and to.get("mode") == "region":
            return self._region_jump(to.get("region"), piece, state, ctx)
        if not isinstance(to, (list, tuple)) or len(to) != 2:
            return []
        px, py = piece["position"]
        nx, ny = px + int(to[0]), py + int(to[1])
        if not self.in_bounds(nx, ny):
            return []
        for b in p.get("block") or []:
            if self.piece_at(state, [px + int(b[0]), py + int(b[1])]):
                return []
        target = self.piece_at(state, [nx, ny])
        if not self._land_ok(p.get("land", "any"), target, piece.get("side")):
            return []
        sub = Context(self.vm, state, piece=piece, dest=[nx, ny], side=piece.get("side"))
        if not sub.eval_conditions(self._conds(p)):
            return []
        return [[nx, ny]]

    def _region_jump(self, region_ref, piece: dict, state: dict,
                     ctx: Context) -> List[List[int]]:
        cells = ctx.region_cells(region_ref, piece.get("side"))
        if cells is None:
            cells = {(x, y) for x in range(self.vm.width) for y in range(self.vm.height)}
        out = []
        for x, y in sorted(cells):
            if [x, y] == list(piece["position"]):
                continue
            target = self.piece_at(state, [x, y])
            if not self._land_ok("any", target, piece.get("side")):
                continue
            sub = Context(self.vm, state, piece=piece, dest=[x, y], side=piece.get("side"))
            if sub.eval_conditions(p.get("where") or p.get("when")):
                out.append([x, y])
        return out

    def _ray(self, p: dict, piece: dict, state: dict, ctx: Context) -> List[List[int]]:
        px, py = piece["position"]
        direction = p.get("dir") or [1, 0]
        max_dist = p.get("max", -1)
        if max_dist == -1:
            max_dist = max(self.vm.width, self.vm.height)
        screens = int(p.get("screens", 0))
        land = p.get("land", "any")
        out: List[List[int]] = []
        found = 0
        for step in range(1, max_dist + 1):
            nx, ny = px + int(direction[0]) * step, py + int(direction[1]) * step
            if not self.in_bounds(nx, ny):
                break
            target = self.piece_at(state, [nx, ny])
            if found < screens:
                if target:
                    found += 1
                elif land == "empty":
                    sub = Context(self.vm, state, piece=piece, dest=[nx, ny], side=piece.get("side"))
                    if sub.eval_conditions(self._conds(p)):
                        out.append([nx, ny])
            else:
                if target:
                    if land in ("any", "enemy") and target.get("side") != piece.get("side"):
                        sub = Context(self.vm, state, piece=piece, dest=[nx, ny], side=piece.get("side"))
                        if sub.eval_conditions(self._conds(p)):
                            out.append([nx, ny])
                    break
                if land in ("any", "empty"):
                    sub = Context(self.vm, state, piece=piece, dest=[nx, ny], side=piece.get("side"))
                    if sub.eval_conditions(self._conds(p)):
                        out.append([nx, ny])
        return out

    def _forward(self, p: dict, piece: dict, state: dict, ctx: Context) -> List[List[int]]:
        steps = int(p.get("steps", 1))
        dy = -1 if piece.get("side") == self.vm.sides[0] else 1
        px, py = piece["position"]
        # 多步前进要求路径畅通
        for s in range(1, steps):
            if not self.in_bounds(px, py + dy * s) or self.piece_at(state, [px, py + dy * s]):
                return []
        nx, ny = px, py + dy * steps
        if not self.in_bounds(nx, ny):
            return []
        target = self.piece_at(state, [nx, ny])
        if not self._land_ok(p.get("land", "any"), target, piece.get("side")):
            return []
        sub = Context(self.vm, state, piece=piece, dest=[nx, ny], side=piece.get("side"))
        if not sub.eval_conditions(p.get("where") or p.get("when")):
            return []
        return [[nx, ny]]

    def place_empty_targets(self, state: dict, region_ref: Any = None) -> List[List[int]]:
        out = []
        for x in range(self.vm.width):
            for y in range(self.vm.height):
                if self.piece_at(state, [x, y]):
                    continue
                if region_ref and not Context(self.vm, state, dest=[x, y]).in_region([x, y], region_ref):
                    continue
                out.append([x, y])
        return out

    # ── 将军 / 将死 / 困毙 / 吃帅 ──────────────────────────────────
    def is_in_check(self, side: str, board_state: dict) -> bool:
        general = next((p for p in board_state.get("pieces", [])
                        if p.get("is_alive", True) and p.get("type") in self.vm.king_types
                        and p.get("side") == side), None)
        if not general:
            return False
        gx, gy = general["position"]

        if self.vm.flying_general:
            other = next((p for p in board_state.get("pieces", [])
                          if p.get("is_alive", True) and p.get("type") in self.vm.king_types
                          and p.get("side") != side), None)
            if other and other["position"][0] == gx:
                y1, y2 = sorted((gy, other["position"][1]))
                blocked = any(p.get("is_alive", True) and p["id"] not in (general["id"], other["id"])
                              and p["position"][0] == gx and y1 < p["position"][1] < y2
                              for p in board_state.get("pieces", []))
                if not blocked:
                    return True

        for p in board_state.get("pieces", []):
            if p.get("is_alive", True) and p.get("side") != side:
                if [gx, gy] in self.get_valid_moves(p, board_state):
                    return True
        return False

    def is_checkmate(self, side: str, board_state: dict) -> bool:
        """与 v2 等价：被将军且无任何一步可解除将军。"""
        if not self.is_in_check(side, board_state):
            return False
        for p in board_state.get("pieces", []):
            if not (p.get("is_alive", True) and p.get("side") == side):
                continue
            for mv in self.get_valid_moves(p, board_state):
                old = p["position"]
                p["position"] = list(mv)
                captured = None
                for q in board_state.get("pieces", []):
                    if q is not p and q.get("is_alive", True) and tuple(q["position"]) == (mv[0], mv[1]):
                        captured = q
                        if not self.is_invulnerable(q):
                            q["is_alive"] = False
                        break
                still = self.is_in_check(side, board_state)
                p["position"] = old
                if captured is not None:
                    captured["is_alive"] = True
                if not still:
                    return False
        return True

    def is_stalemate(self, side: str, board_state: dict) -> bool:
        """困毙：无任何"不送将"着法且未被将军。

        注意：这里不能直接用 get_legal_moves —— self_check_guard 关闭时它包含
        送将着法，会让困毙永不触发。困毙是终局判定，必须按"走完后己方将帅
        是否安全"逐着模拟（无将帅的棋种该检查恒为安全）。
        """
        if self.is_in_check(side, board_state):
            return False
        has_piece = False
        for p in board_state.get("pieces", []):
            if not (p.get("is_alive", True) and p.get("side") == side):
                continue
            has_piece = True
            for mv in self.get_valid_moves(p, board_state):
                if self._move_keeps_king_safe(p, board_state, mv):
                    return False
        return has_piece

    def general_captured(self, board_state: dict) -> Optional[str]:
        alive = {side: any(p.get("is_alive", True) and p.get("type") in self.vm.king_types
                           and p.get("side") == side for p in board_state.get("pieces", []))
                 for side in self.vm.sides}
        for side in self.vm.sides:
            if not alive.get(side):
                return self.vm.other(side)
        return None


__all__ = ["MoveInterpreter"]
