"""棋盘几何（通用，不含任何棋规）：区域 / 方向 / 视线 / 对称展开 / 占位索引。

几何是「语言」的一部分：它只回答「哪些格子在哪个区域」「沿这个方向依次是哪几格」
「这组偏移向量在对称群下有哪些等价形态」，不回答「谁能怎么走」——
后者写在 game.json 的 defs 里。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

Cell = Tuple[int, int]

# ── 对称群 ────────────────────────────────────────────────────────


def _dedup(vecs: Iterable[Sequence[int]]) -> List[List[int]]:
    out: List[List[int]] = []
    for v in vecs:
        vv = [int(v[0]), int(v[1])]
        if vv not in out:
            out.append(vv)
    return out


def _rot(v: Sequence[int], dx: int, dy: int) -> List[int]:
    return [int(v[0]) * dx - int(v[1]) * dy, int(v[0]) * dy + int(v[1]) * dx]


def _orbit4(v: Sequence[int]) -> List[List[int]]:
    return _dedup([v, _rot(v, 0, 1), _rot(v, -1, 0), _rot(v, 0, -1)])


def _orbit8(v: Sequence[int]) -> List[List[int]]:
    """二面体群 8 元：旋转 4 + 镜像 4（轴/对角向量自然退化成 4 元）。"""
    x, y = int(v[0]), int(v[1])
    out = [v, _rot(v, 0, 1), _rot(v, -1, 0), _rot(v, 0, -1),
           [x, -y], [-x, y], [y, x], [-y, -x]]
    return _dedup(out)


def _rot_for(base: Sequence[int], target: Sequence[int]) -> Tuple[int, int]:
    for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
        if _rot(base, dx, dy) == [int(target[0]), int(target[1])]:
            return (dx, dy)
    return (1, 0)


_SYM_CACHE: Dict[Tuple, List[Dict[str, List[List[int]]]]] = {}


def sym_expand(to: Sequence[int], block: Any, sym: str) -> List[Dict[str, Any]]:
    """把 (方向向量, 阻挡偏移) 按对称群展开成若干等价形态。

    返回 [{"to": [dx,dy], "block": [[..],..]}, ...]（与 xiangqi v3 的
    expand_sym 语义逐项一致：rotate4 / rotate4_mirror / rotate8 / mirror_x /
    mirror_y / mirror / none）。结果按参数缓存——展开是纯几何，不随局面变。
    """
    key_to = (int(to[0]), int(to[1]))
    key_block = tuple((int(b[0]), int(b[1])) for b in (block or ()))
    cache_key = (key_to, key_block, str(sym or "none").lower())
    hit = _SYM_CACHE.get(cache_key)
    if hit is not None:
        return hit

    base = [key_to[0], key_to[1]]
    blocks = [list(b) for b in key_block]
    s = cache_key[2] or "none"

    def emit(d: Sequence[int], m: Tuple[int, int]) -> Dict[str, Any]:
        return {"to": [int(d[0]), int(d[1])],
                "block": [_rot(b, m[0], m[1]) for b in blocks]}

    out: List[Dict[str, Any]] = []
    if s in ("", "none"):
        out = [{"to": base, "block": blocks}]
    elif s == "rotate4":
        out = [emit(d, _rot_for(base, d)) for d in _orbit4(base)]
    elif s == "rotate4_mirror":
        for d in _orbit4(base):
            m = _rot_for(base, d)
            out.append(emit(d, m))
            out.append({"to": [d[0], -d[1]],
                        "block": [[b[0], -b[1]] for b in emit(d, m)["block"]]})
    elif s == "rotate8":
        out = [emit(d, _rot_for(base, d)) for d in _orbit8(base)]
    elif s == "mirror_x":
        out = [emit(base, (1, 0)), emit([-base[0], base[1]], (-1, 0))]
    elif s == "mirror_y":
        out = [emit(base, (1, 0)), emit([base[0], -base[1]], (1, 0))]
    elif s == "mirror":
        out = [emit(base, (1, 0)), emit([-base[0], base[1]], (-1, 0)),
               emit([base[0], -base[1]], (1, 0)), emit([-base[0], -base[1]], (-1, 0))]
    else:
        raise ValueError(f"未知 sym: {sym!r}")

    # 去重（mirror / rotate 组合可能出现同一 to）
    seen = set()
    uniq: List[Dict[str, Any]] = []
    for item in out:
        k = (tuple(item["to"]), tuple(tuple(b) for b in item["block"]))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(item)

    if len(_SYM_CACHE) < 512:
        _SYM_CACHE[cache_key] = uniq
    return uniq


SYMS = ("none", "rotate4", "rotate4_mirror", "rotate8",
        "mirror_x", "mirror_y", "mirror")


# ── 静态棋盘几何（编译期产出，不可变）────────────────────────────
class Region:
    __slots__ = ("cells", "by_side")

    def __init__(self, cells: Optional[frozenset] = None,
                 by_side: Optional[Dict[str, frozenset]] = None):
        self.cells = cells
        self.by_side = by_side


class Board:
    """棋盘静态几何：尺寸 / 命名区域 / 河界线。

    区域在编译期就展开成 frozenset，运行期只做 O(1) 成员判断。
    """

    __slots__ = ("width", "height", "regions", "river_line", "all_cells",
                 "cell_list", "sides")

    def __init__(self, width: int, height: int,
                 regions: Optional[Dict[str, Region]] = None,
                 river_line: Optional[int] = None,
                 sides: Sequence[str] = ("red", "black")):
        self.width = int(width)
        self.height = int(height)
        self.regions: Dict[str, Region] = dict(regions or {})
        self.river_line = river_line
        self.sides = tuple(sides)
        self.cell_list = [[x, y] for y in range(self.height) for x in range(self.width)]
        self.all_cells = frozenset((x, y) for y in range(self.height) for x in range(self.width))

    # ── 区域 ────────────────────────────────────────────────────
    def region_set(self, name: Any, side: Optional[str] = None) -> frozenset:
        if name is None:
            return self.all_cells
        if isinstance(name, str) and name.startswith("$"):
            name = name[1:]
        if name in ("board", "all", "cells", "full_board"):
            return self.all_cells
        reg = self.regions.get(name)
        if reg is None:
            return frozenset()
        if reg.by_side is not None:
            if side is not None and side in reg.by_side:
                return reg.by_side[side]
            # 未指定阵营时取两侧并集（谓词里通常已绑定 side）
            union: set = set()
            for v in reg.by_side.values():
                union |= v
            return frozenset(union)
        return reg.cells or frozenset()

    def region_list(self, name: Any, side: Optional[str] = None) -> List[List[int]]:
        cells = self.region_set(name, side)
        return [[x, y] for (x, y) in sorted(cells)]


# ── 局面视图（每个求值根建一次）──────────────────────────────────
class View:
    """把 state 的棋子列表建成 O(1) 占位索引 + 存活列表。

    「按棋子位置查棋子」是内核最热的操作：v3 每次 linear scan 32 枚棋子，
    v4 换成 dict 索引。视图随状态变化重建（建一次 ~3µs）。
    """

    __slots__ = ("state", "board", "by_pos", "by_id", "alive", "_regions")

    def __init__(self, state: Dict[str, Any], board: Board):
        self.state = state if isinstance(state, dict) else {}
        self.board = board
        self._regions: Dict[Tuple, List[List[int]]] = {}
        self.rebuild()

    def rebuild(self) -> "View":
        by_pos: Dict[Cell, dict] = {}
        by_id: Dict[Any, dict] = {}
        alive: List[dict] = []
        for p in self.state.get("pieces") or ():
            if not p.get("is_alive", True):
                continue
            alive.append(p)
            pid = p.get("id")
            if pid is not None:
                by_id[pid] = p
            pos = p.get("position")
            if isinstance(pos, (list, tuple)) and len(pos) == 2:
                by_pos[(int(pos[0]), int(pos[1]))] = p
        self.by_pos = by_pos
        self.by_id = by_id
        self.alive = alive
        return self

    def piece_by_id(self, pid: Any) -> Optional[dict]:
        return self.by_id.get(pid) if pid is not None else None

    # ── 查询 ────────────────────────────────────────────────────
    def piece_at(self, pos: Any) -> Optional[dict]:
        if not isinstance(pos, (list, tuple)) or len(pos) != 2:
            return None
        try:
            return self.by_pos.get((int(pos[0]), int(pos[1])))
        except (TypeError, ValueError):
            return None

    def in_bounds(self, pos: Any) -> bool:
        if not isinstance(pos, (list, tuple)) or len(pos) != 2:
            return False
        try:
            x, y = int(pos[0]), int(pos[1])
        except (TypeError, ValueError):
            return False
        return 0 <= x < self.board.width and 0 <= y < self.board.height

    def region_cells(self, name: Any, side: Optional[str]) -> List[List[int]]:
        key = (name, side)
        hit = self._regions.get(key)
        if hit is None:
            hit = self.board.region_list(name, side)
            self._regions[key] = hit
        return hit

    def ray(self, pos: Any, direction: Any, max_steps: Any = None,
            pass_through: bool = False) -> List[List[int]]:
        """沿方向走到棋盘边。

        - 默认（pass_through=False）：**遇到第一个棋子后把它也纳入并停止**。
          返回经过的格子列表（含被占据的那一格）。「被挡在那里」还是
          「吃掉它」由表达式自己决定（见 game.json 的 move.* 定义）。
        - pass_through=True：**穿透棋子**，返回整条射线上的所有格子，只受
          棋盘边界与 max_steps 限制。用于「沿整条直线统计连续同色子」这类
          几何需求（五子棋连珠、黑白棋夹子、车炮线扫等），不必自己拆成一格
          一格再拼。默认值保持旧语义，象棋 move.ray 的「撞首子即停」不受影响。
        """
        if not (isinstance(pos, (list, tuple)) and len(pos) == 2):
            return []
        if not (isinstance(direction, (list, tuple)) and len(direction) == 2):
            return []
        x, y = int(pos[0]), int(pos[1])
        dx, dy = int(direction[0]), int(direction[1])
        if dx == 0 and dy == 0:
            return []
        width, height = self.board.width, self.board.height
        limit = None
        if isinstance(max_steps, (int, float)) and max_steps >= 0:
            limit = int(max_steps)
        out: List[List[int]] = []
        by_pos = self.by_pos
        step = 0
        cx, cy = x + dx, y + dy
        while 0 <= cx < width and 0 <= cy < height:
            out.append([cx, cy])
            step += 1
            if (cx, cy) in by_pos and not pass_through:
                break                      # 撞到棋子：纳入该格并停止
            if limit is not None and step >= limit:
                break
            cx += dx
            cy += dy
        return out

    def neighbors(self, pos: Any, mode: str = "orth") -> List[List[int]]:
        if not (isinstance(pos, (list, tuple)) and len(pos) == 2):
            return []
        x, y = int(pos[0]), int(pos[1])
        if mode == "diag":
            deltas = ((1, 1), (1, -1), (-1, 1), (-1, -1))
        elif mode == "all":
            deltas = ((1, 0), (0, 1), (-1, 0), (0, -1),
                      (1, 1), (1, -1), (-1, 1), (-1, -1))
        else:
            deltas = ((1, 0), (0, 1), (-1, 0), (0, -1))
        out = []
        for dx, dy in deltas:
            nx, ny = x + dx, y + dy
            if 0 <= nx < self.board.width and 0 <= ny < self.board.height:
                out.append([nx, ny])
        return out


__all__ = ["Board", "Region", "View", "sym_expand", "SYMS"]
