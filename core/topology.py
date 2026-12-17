"""声明式棋盘拓扑 / 视觉的合法性校验（V420 §2 / §7）。

纯函数、零依赖引擎：给定 game.json 的原始 dict（以及可选 manifest dict），
返回 ``(errors, warnings)``。错误串带 JSON 路径前缀，可直接在 Agent 反馈里定位。

设计约束：
  · 只在 board.topology / board.visual 存在时才校验 —— 旧棋种（无这两个分区）
    一律放行，保证五棋种零回归。
  · 只做「声明自洽」校验（坐标/尺寸/枚举/矩形相交），不解释玩法、不写死棋种。
  · manifest 不一致只警告（P0 派生后理应一致），不硬拦。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

LINE_STYLES = {"single", "double", "thick"}
ZONE_SHAPES = {"rect", "polygon", "diamond"}
EDGE_TYPES = {"road", "rail", "diag", "portal"}
LAYER_IDS = {"zones", "lines", "grid", "markers", "pieces"}


def _coord(pt: Any, path: str, cols: int | None, rows: int | None,
           errors: List[str]) -> Tuple[int, int] | None:
    """校验一个 [col,row] 格坐标，合法时返回 (c, r)。"""
    if (not isinstance(pt, (list, tuple)) or len(pt) != 2
            or not isinstance(pt[0], int) or isinstance(pt[0], bool)
            or not isinstance(pt[1], int) or isinstance(pt[1], bool)):
        errors.append(f"{path} 必须是整数格坐标 [col,row]，实际 {pt!r}")
        return None
    c, r = pt[0], pt[1]
    if cols is not None and rows is not None and not (0 <= c < cols and 0 <= r < rows):
        errors.append(f"{path} 坐标 [{c},{r}] 越界（合法范围 col 0~{cols - 1}, row 0~{rows - 1}）")
        return None
    return c, r


def _size(board: Dict[str, Any]) -> Tuple[int | None, int | None]:
    size = board.get("size")
    if isinstance(size, (list, tuple)) and len(size) == 2:
        try:
            c, r = int(size[0]), int(size[1])
            if c > 0 and r > 0:
                return c, r
        except (TypeError, ValueError):
            pass
    return None, None


def check_board_topology(game: Dict[str, Any],
                         manifest: Dict[str, Any] | None = None
                         ) -> Tuple[List[str], List[str]]:
    """校验 game.json.board.topology / visual 的声明合法性。

    Args:
        game: game.json 原始 dict。
        manifest: 可选 manifest dict；给定时追加 name/size 一致性警告。

    Returns:
        (errors, warnings)。errors 非空表示拓扑非法（应拒绝/打回）。
    """
    errors: List[str] = []
    warnings: List[str] = []
    if not isinstance(game, dict):
        return errors, warnings
    board = game.get("board")
    if not isinstance(board, dict):
        return errors, warnings
    topo = board.get("topology")
    visual = board.get("visual")
    if topo is None and visual is None:
        return errors, warnings  # 旧棋种：无声明即无需校验，零回归

    size_c, size_r = _size(board)
    cols, rows = size_c, size_r

    if topo is not None:
        if not isinstance(topo, dict):
            errors.append("board.topology 必须是对象")
            topo = None

    if isinstance(topo, dict):
        version = topo.get("version")
        if isinstance(version, bool) or not isinstance(version, int):
            errors.append(f"board.topology.version 必须是整数（当前 1），实际 {version!r}")
        elif version != 1:
            warnings.append(f"board.topology.version={version} 非当前版本 1，前端可能不识别")

        grid = topo.get("grid")
        if grid is not None:
            if not isinstance(grid, dict):
                errors.append("board.topology.grid 必须是对象")
            else:
                gc, gr = grid.get("cols"), grid.get("rows")
                for key, val in (("cols", gc), ("rows", gr)):
                    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                        errors.append(f"board.topology.grid.{key} 必须是正整数，实际 {val!r}")
                if (isinstance(gc, int) and not isinstance(gc, bool) and gc > 0
                        and isinstance(gr, int) and not isinstance(gr, bool) and gr > 0):
                    cols, rows = gc, gr
                    if size_c is not None and size_r is not None and (gc, gr) != (size_c, size_r):
                        errors.append(
                            f"board.topology.grid 尺寸 [{gc},{gr}] 与 board.size [{size_c},{size_r}] 不一致；"
                            f"两者必须相同（grid.cols/rows ↔ size）")

        lines = topo.get("lines")
        if lines is not None and not isinstance(lines, list):
            errors.append("board.topology.lines 必须是数组")
        elif isinstance(lines, list):
            for i, ln in enumerate(lines):
                pre = f"board.topology.lines[{i}]"
                if not isinstance(ln, dict):
                    errors.append(f"{pre} 必须是对象")
                    continue
                pts = ln.get("points")
                if not isinstance(pts, list) or len(pts) < 2:
                    errors.append(f"{pre}.points 至少需要 2 个点，实际 {pts!r}")
                else:
                    for j, pt in enumerate(pts):
                        _coord(pt, f"{pre}.points[{j}]", cols, rows, errors)
                style = ln.get("style")
                if style is not None and style not in LINE_STYLES:
                    errors.append(f"{pre}.style={style!r} 非法，允许 {sorted(LINE_STYLES)}")

        zones = topo.get("zones")
        if zones is not None and not isinstance(zones, list):
            errors.append("board.topology.zones 必须是数组")
        elif isinstance(zones, list):
            boxes: List[Tuple[str, int, int, int, int]] = []
            for i, z in enumerate(zones):
                pre = f"board.topology.zones[{i}]"
                if not isinstance(z, dict):
                    errors.append(f"{pre} 必须是对象")
                    continue
                shape = z.get("shape")
                if shape not in ZONE_SHAPES:
                    errors.append(f"{pre}.shape={shape!r} 非法，允许 {sorted(ZONE_SHAPES)}")
                pts = z.get("points")
                if not isinstance(pts, list) or len(pts) < 2:
                    errors.append(f"{pre}.points 至少需要 2 个顶点，实际 {pts!r}")
                    continue
                cs, rs = [], []
                for j, pt in enumerate(pts):
                    ok = _coord(pt, f"{pre}.points[{j}]", cols, rows, errors)
                    if ok:
                        cs.append(ok[0])
                        rs.append(ok[1])
                if cs and rs:
                    boxes.append((str(z.get("id") or i), min(cs), max(cs), min(rs), max(rs)))
            # 对角线矩形相交检测：bbox 正面积重叠即判重叠
            for a in range(len(boxes)):
                for bb in range(a + 1, len(boxes)):
                    _, c1a, c1b, r1a, r1b = boxes[a]
                    _, c2a, c2b, r2a, r2b = boxes[bb]
                    if max(c1a, c2a) < min(c1b, c2b) and max(r1a, r2a) < min(r1b, r2b):
                        errors.append(
                            f"board.topology.zones 重叠：{boxes[a][0]} 与 {boxes[bb][0]} 的矩形区域相交")

        edges = topo.get("edges")
        if edges is not None and not isinstance(edges, list):
            errors.append("board.topology.edges 必须是数组")
        elif isinstance(edges, list):
            for i, e in enumerate(edges):
                pre = f"board.topology.edges[{i}]"
                if not isinstance(e, dict):
                    errors.append(f"{pre} 必须是对象")
                    continue
                frm, to = e.get("from"), e.get("to")
                if not isinstance(frm, (list, tuple)) or len(frm) != 2:
                    errors.append(f"{pre}.from 不能为空，必须是格坐标 [col,row]，实际 {frm!r}")
                else:
                    _coord(frm, f"{pre}.from", cols, rows, errors)
                if not isinstance(to, (list, tuple)) or len(to) != 2:
                    errors.append(f"{pre}.to 不能为空，必须是格坐标 [col,row]，实际 {to!r}")
                else:
                    _coord(to, f"{pre}.to", cols, rows, errors)
                et = e.get("type")
                if et not in EDGE_TYPES:
                    errors.append(f"{pre}.type={et!r} 非法，允许 {sorted(EDGE_TYPES)}")

        markers = topo.get("markers")
        if markers is not None and not isinstance(markers, list):
            errors.append("board.topology.markers 必须是数组")
        elif isinstance(markers, list):
            for i, mk in enumerate(markers):
                pre = f"board.topology.markers[{i}]"
                if not isinstance(mk, dict):
                    errors.append(f"{pre} 必须是对象")
                    continue
                at = mk.get("at")
                if not isinstance(at, (list, tuple)) or len(at) != 2:
                    errors.append(f"{pre}.at 必须是格坐标 [col,row]，实际 {at!r}")
                else:
                    _coord(at, f"{pre}.at", cols, rows, errors)

    if visual is not None:
        if not isinstance(visual, dict):
            errors.append("board.visual 必须是对象")
        else:
            layers = visual.get("layers")
            if layers is not None:
                if not isinstance(layers, list):
                    errors.append("board.visual.layers 必须是数组")
                else:
                    for i, lay in enumerate(layers):
                        if lay not in LAYER_IDS:
                            errors.append(
                                f"board.visual.layers[{i}]={lay!r} 非法，允许 {sorted(LAYER_IDS)}")

    # manifest 一致性：只警告，不拦（P0 派生后理应一致）
    if isinstance(manifest, dict):
        mname = manifest.get("name")
        gname = (game.get("meta") or {}).get("name") if isinstance(game.get("meta"), dict) else None
        if mname and gname and mname != gname:
            warnings.append(
                f"manifest.name={mname!r} 与 game.json.meta.name={gname!r} 不一致（应从 game.json 派生）")
        if size_c is not None and size_r is not None:
            mw, mh = manifest.get("width"), manifest.get("height")
            if (mw is not None or mh is not None) and (mw, mh) != (size_c, size_r):
                warnings.append(
                    f"manifest 尺寸 {mw}×{mh} 与 game.json.board.size {size_c}×{size_r} 不一致（应从 board.size 派生）")

    return errors, warnings
