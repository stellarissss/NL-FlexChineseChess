#!/usr/bin/env python3
"""V420 P0「明棋拓扑 + SSOT 统一」工程侧回归（验证驱动）。

覆盖：
  · ENG-A 派生层透传：export_configs / _apply_derived_configs / manifest 身份派生
  · ENG-B 写入保护：write_file 对 game.json 的 defs/pieces 骤降保护 + 零误报
  · ENG-C 拓扑校验：grid/size、坐标越界、空 from/to、zone 重叠、type/layers 非法、manifest 警告

用法：python tools/test_v420_topology.py
"""
from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "tools"), str(ROOT / "games" / "xiangqi")):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.compiler import load_game                       # noqa: E402
from core.lang.engine import RulesEngine                  # noqa: E402
from core.state import GameSession                        # noqa: E402
from agent.workspace import Build                         # noqa: E402
from agent.tools import ToolContext, dispatch              # noqa: E402
import agent.validate as V                                # noqa: E402

try:
    from agent.validate import check_topology as validate_check_topology
except Exception:
    validate_check_topology = None

try:
    from core.topology import check_board_topology
except Exception:                                          # red-phase 友好
    check_board_topology = None

try:
    from agent.tools import _sudden_drop_reason
except Exception:
    _sudden_drop_reason = None

PASS = FAIL = 0
FAILS: list = []


def check(name: str, cond: bool, detail: Any = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(f"{name}: {detail}")
        print(f"  FAIL {name}: {detail}")


BASE = load_game(ROOT / "games" / "xiangqi" / "game.json")
FIXTURE = json.loads((ROOT / "tools" / "fixtures" / "junqi_ming_topology.json").read_text(encoding="utf-8"))


# ══════════════════ ENG-A：派生层 ══════════════════
class _FakeEngine:
    def __init__(self, derived: Dict[str, Any], game: Dict[str, Any]):
        self._derived = derived
        self.game = game

    def export_configs(self):
        return copy.deepcopy(self._derived)

    def new_state(self):
        return {}


class _Sess:
    def __init__(self, configs, engine, build_dir, manifest):
        self.configs = configs
        self.engine = engine
        self.build_dir = Path(build_dir)
        self.game_id = "xiangqi"
        self.manifest = manifest

    def _game_dir(self, game_id, build_dir):
        return Path(build_dir) / "games" / game_id


def t_export_configs_passthrough():
    g = copy.deepcopy(BASE)
    topo = copy.deepcopy(FIXTURE["board"]["topology"])
    vis = copy.deepcopy(FIXTURE["board"]["visual"])
    g["board"]["topology"] = topo
    g["board"]["visual"] = vis
    eng = RulesEngine({}, game=g, game_id="xiangqi")
    out = eng.export_configs()
    board = out.get("board") or {}
    check("A.export.topology_present", isinstance(board.get("topology"), dict), board.keys())
    check("A.export.topology_full", board.get("topology", {}).get("version") == 1
          and len(board.get("topology", {}).get("lines") or []) == 3,
          board.get("topology"))
    check("A.export.visual_present", isinstance(board.get("visual"), dict)
          and "layers" in board.get("visual", {}), board.get("visual"))
    check("A.export.geometry_kept", isinstance(board.get("geometry"), dict)
          and board["geometry"].get("width") == 9, board.get("geometry"))
    check("A.export.appearance_kept", isinstance(board.get("appearance"), dict), board.get("appearance"))
    # deepcopy 而非引用
    if isinstance(board.get("topology"), dict):
        board["topology"]["grid"]["cols"] = 999
        check("A.export.deepcopy", g["board"]["topology"]["grid"]["cols"] == 5,
              g["board"]["topology"]["grid"])
    else:
        check("A.export.deepcopy", False, "topology 未透传，无法验证 deepcopy")


def t_export_configs_no_topology():
    eng = RulesEngine({}, game=copy.deepcopy(BASE), game_id="xiangqi")
    board = eng.export_configs().get("board") or {}
    check("A.export.legacy_no_topology_key", "topology" not in board and "visual" not in board,
          list(board.keys()))
    check("A.export.legacy_geometry_intact", board.get("geometry", {}).get("height") == 10,
          board.get("geometry"))


def t_apply_derived_merge():
    # derived 含 topology/visual → 应合并进 configs.board
    derived = {"board": {"geometry": {"width": 5, "height": 12},
                         "appearance": {"x": 1},
                         "topology": {"version": 1, "grid": {"cols": 5, "rows": 12}},
                         "visual": {"layers": ["grid", "pieces"]}}}
    sess = _Sess({"board": {"geometry": {"width": 9, "height": 10}, "appearance": {}}},
                 _FakeEngine(derived, FIXTURE), ROOT, {})
    GameSession._apply_derived_configs(sess)
    b = sess.configs["board"]
    check("A.derived.topology_merged", b.get("topology", {}).get("grid", {}).get("rows") == 12, b)
    check("A.derived.visual_merged", b.get("visual", {}).get("layers") == ["grid", "pieces"], b)
    check("A.derived.geometry_updated", b["geometry"]["width"] == 5, b["geometry"])

    # derived 无 topology → 磁盘旧值必须保留（兼容旧 build，不清空）
    derived2 = {"board": {"geometry": {"width": 9, "height": 10}, "appearance": {}}}
    old = {"board": {"geometry": {"width": 9, "height": 10},
                     "topology": {"version": 1, "grid": {"cols": 9, "rows": 10}},
                     "visual": {"layers": ["grid"]}}}
    sess2 = _Sess(old, _FakeEngine(derived2, BASE), ROOT, {})
    GameSession._apply_derived_configs(sess2)
    b2 = sess2.configs["board"]
    check("A.derived.no_clear_topology", b2.get("topology", {}).get("grid", {}).get("cols") == 9, b2)
    check("A.derived.no_clear_visual", b2.get("visual", {}).get("layers") == ["grid"], b2)


def t_manifest_identity():
    # 内存派生 + 磁盘回填（build_dir 为临时目录，绕过 CODE_ROOT 只读保护）
    g = copy.deepcopy(FIXTURE)
    with tempfile.TemporaryDirectory(prefix="v420-mf-") as td:
        gdir = Path(td) / "games" / "xiangqi"
        gdir.mkdir(parents=True)
        (gdir / "manifest.json").write_text(json.dumps({
            "id": "xiangqi", "name": "旧名字", "width": 9, "height": 10, "interaction": "move"
        }, ensure_ascii=False), encoding="utf-8")
        (gdir / "game.json").write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
        eng = RulesEngine({}, game=g, game_id="xiangqi")
        sess = _Sess({}, eng, td, {"id": "xiangqi", "name": "旧名字", "width": 9, "height": 10})
        if hasattr(GameSession, "_sync_manifest_identity"):
            GameSession._sync_manifest_identity(sess)
            check("A.manifest.memory_name", sess.manifest.get("name") == "明棋军棋", sess.manifest)
            check("A.manifest.memory_size", sess.manifest.get("width") == 5 and sess.manifest.get("height") == 12, sess.manifest)
            disk = json.loads((gdir / "manifest.json").read_text(encoding="utf-8"))
            check("A.manifest.disk_name", disk.get("name") == "明棋军棋", disk)
            check("A.manifest.disk_size", disk.get("width") == 5 and disk.get("height") == 12, disk)
            check("A.manifest.other_fields_kept", disk.get("id") == "xiangqi", disk)
        else:
            check("A.manifest.method_exists", False, "_sync_manifest_identity 未实现")


# ══════════════════ ENG-B：写入保护 ══════════════════
def _temp_ctx(old_game: dict):
    root = Path(tempfile.mkdtemp(prefix="v420-wg-"))
    b = Build("v420-wg", root)
    rel = "games/xiangqi/game.json"
    b.write(rel, json.dumps(old_game, ensure_ascii=False, indent=2))
    ctx = ToolContext(b, "xiangqi", allowed_files=[rel])
    return b, ctx, rel


def t_write_guard_drop():
    if _sudden_drop_reason is None:
        check("B.guard.helper_exists", False, "_sudden_drop_reason 未实现")
        return
    old = copy.deepcopy(BASE)
    # 新内容：defs/pieces 键数骤降 >50%，同一棋种（name/size 不变）→ 拒绝
    new = copy.deepcopy(BASE)
    new["defs"] = dict(list(new["defs"].items())[:2])
    new["pieces"] = dict(list(new["pieces"].items())[:2])
    reason = _sudden_drop_reason(json.dumps(old, ensure_ascii=False),
                                 json.dumps(new, ensure_ascii=False),
                                 "", {})
    check("B.guard.drop_rejected", bool(reason), reason)
    check("B.guard.hint_patch_rules", ("patch_rules" in reason or "结构化" in reason), reason)

    # 合法换棋种：name/size/pieces 全变 → 放行（零误报）
    swap = copy.deepcopy(FIXTURE)
    reason2 = _sudden_drop_reason(json.dumps(old, ensure_ascii=False),
                                  json.dumps(swap, ensure_ascii=False),
                                  "把象棋改成五子棋", {})
    check("B.guard.game_swap_allowed", not reason2, reason2)

    # 原有五棋种整份重写（defs 变少但 pieces 全不同）→ 放行
    few = copy.deepcopy(BASE)
    few["defs"] = {"stone": copy.deepcopy(list(BASE["defs"].values())[0])}
    few["pieces"] = {"stone": {"labels": {"red": "●", "black": "○"}, "value": 1, "moves": []}}
    few["meta"] = {"name": "五子棋"}
    few["board"] = copy.deepcopy(BASE["board"])
    few["board"]["size"] = [15, 15]
    reason3 = _sudden_drop_reason(json.dumps(old, ensure_ascii=False),
                                  json.dumps(few, ensure_ascii=False), "", {})
    check("B.guard.gomoku_rewrite_allowed", not reason3, reason3)

    # 显式参数放行
    reason4 = _sudden_drop_reason(json.dumps(old, ensure_ascii=False),
                                  json.dumps(new, ensure_ascii=False), "", {"allow_defs_drop": True})
    check("B.guard.explicit_optout", not reason4, reason4)

    # 用户明确要求精简
    reason5 = _sudden_drop_reason(json.dumps(old, ensure_ascii=False),
                                  json.dumps(new, ensure_ascii=False), "精简棋子，只保留两种", {})
    check("B.guard.command_reduce_allowed", not reason5, reason5)

    # 小幅变化不触发
    small = copy.deepcopy(BASE)
    reason6 = _sudden_drop_reason(json.dumps(old, ensure_ascii=False),
                                  json.dumps(small, ensure_ascii=False), "", {})
    check("B.guard.no_false_positive_small", not reason6, reason6)


def t_write_guard_real_fixtures():
    """零误报铁证：五子棋/黑白棋/斗兽棋的真实夹具整份重写不得触发保护。"""
    if _sudden_drop_reason is None:
        return
    try:
        import v4_fixtures as F
    except Exception as exc:
        check("B.fixtures.import", False, str(exc))
        return
    old_text = json.dumps(BASE, ensure_ascii=False)
    for nm, g in (("gomoku", F.gomoku_game()),
                  ("othello", F.othello_game()),
                  ("doubeast", F.doubeast_game())):
        reason = _sudden_drop_reason(old_text, json.dumps(g, ensure_ascii=False), "", {})
        check(f"B.fixtures.{nm}_allowed", not reason, reason)


def t_write_guard_dispatch():
    # 端到端（V4.3.0 自由度契约）：腰斩写不再被拒——照常落盘，仅随 OK 返回告警
    old = copy.deepcopy(BASE)
    new = copy.deepcopy(BASE)
    new["defs"] = dict(list(new["defs"].items())[:2])
    new["pieces"] = dict(list(new["pieces"].items())[:2])
    b, ctx, rel = _temp_ctx(old)
    msg = asyncio.run(dispatch(ctx, "write_file", {
        "path": rel, "content": json.dumps(new, ensure_ascii=False)}))
    # V4.3.0：腰斩写放行（不 reject），返回 OK + 告警关键词；玩家手动撤回兜底
    check("B.dispatch.drop_warn_allowed", msg.startswith("OK") and
          ("腰斩" in msg or "骤降" in msg or "告警" in msg or "⚠" in msg or "已放行" in msg), msg)
    disk = json.loads(b.read(rel))
    # V4.3.0：不再保护性"磁盘不变"，新内容须真实落盘（defs/pieces 已骤降）
    check("B.dispatch.disk_written",
          len(disk["defs"]) == len(new["defs"]) and len(disk["pieces"]) == len(new["pieces"]),
          f"defs={len(disk['defs'])} pieces={len(disk['pieces'])}")

    # 合法重写经 dispatch 放行
    b2, ctx2, rel2 = _temp_ctx(old)
    swap = copy.deepcopy(FIXTURE)
    msg2 = asyncio.run(dispatch(ctx2, "write_file", {
        "path": rel2, "content": json.dumps(swap, ensure_ascii=False)}))
    check("B.dispatch.swap_ok", msg2.startswith("OK"), msg2)


# ══════════════════ ENG-C：拓扑校验 ══════════════════
def _err(errors, needle):
    return any(needle in str(e) for e in errors)


def t_topology_valid():
    if check_board_topology is None:
        check("C.validator.exists", False, "core.topology 未实现")
        return
    errs, warns = check_board_topology(FIXTURE, {"name": "明棋军棋", "width": 5, "height": 12})
    check("C.valid.no_errors", not errs, errs)
    check("C.valid.no_warn", not warns, warns)


def t_topology_illegal():
    if check_board_topology is None:
        check("C.illegal.validator", False, "core.topology 未实现")
        return
    # grid/size 不一致
    g = copy.deepcopy(FIXTURE); g["board"]["topology"]["grid"]["cols"] = 9
    e, _ = check_board_topology(g, None)
    check("C.grid.size_mismatch", _err(e, "grid") and _err(e, "size"), e)
    # 坐标越界（line point）
    g = copy.deepcopy(FIXTURE); g["board"]["topology"]["lines"][0]["points"][1] = [4, 99]
    e, _ = check_board_topology(g, None)
    check("C.coord.out_of_bounds", _err(e, "越界"), e)
    # 坐标非整数
    g = copy.deepcopy(FIXTURE); g["board"]["topology"]["markers"][0]["at"] = ["x", 1]
    e, _ = check_board_topology(g, None)
    check("C.coord.not_int", bool(e), e)
    # 空 from
    g = copy.deepcopy(FIXTURE); g["board"]["topology"]["edges"][0]["from"] = []
    e, _ = check_board_topology(g, None)
    check("C.edge.empty_from", _err(e, "from"), e)
    # 非法 type
    g = copy.deepcopy(FIXTURE); g["board"]["topology"]["edges"][0]["type"] = "teleport"
    e, _ = check_board_topology(g, None)
    check("C.edge.bad_type", _err(e, "type"), e)
    # zone 重叠：制造两个 bbox 相交的 zone
    g = copy.deepcopy(FIXTURE)
    g["board"]["topology"]["zones"].append(
        {"id": "camp-overlap", "shape": "diamond",
         "points": [[1, 2], [2, 2], [1, 3], [2, 3]], "fill": "#000", "stroke": "#000", "label": None})
    e, _ = check_board_topology(g, None)
    check("C.zone.overlap", _err(e, "重叠") or _err(e, "overlap"), e)
    # 非法 layers
    g = copy.deepcopy(FIXTURE); g["board"]["visual"]["layers"] = ["zones", "css"]
    e, _ = check_board_topology(g, None)
    check("C.visual.bad_layer", _err(e, "layers"), e)
    # manifest 不一致 → 仅警告
    g = copy.deepcopy(FIXTURE)
    e, w = check_board_topology(g, {"name": "错位名字", "width": 9, "height": 10})
    check("C.manifest.warn_only", not e and bool(w), (e, w))


def t_validate_integration():
    if validate_check_topology is None:
        check("C.validate.iface", False, "agent.validate.check_topology 未实现")
        return
    # agent.validate.check_topology 能从 build 读 game.json 并回报
    root = Path(tempfile.mkdtemp(prefix="v420-val-"))
    b = Build("v420-val", root)
    gdir = root / "games" / "xiangqi"
    gdir.mkdir(parents=True)
    (gdir / "game.json").write_text(json.dumps(FIXTURE, ensure_ascii=False), encoding="utf-8")
    (gdir / "manifest.json").write_text(json.dumps(
        {"name": "明棋军棋", "width": 5, "height": 12}, ensure_ascii=False), encoding="utf-8")
    errs, warns = validate_check_topology(b, "xiangqi")
    check("C.validate.iface", isinstance(errs, list) and isinstance(warns, list), (errs, warns))
    check("C.validate.valid_ok", not errs, errs)

    # 非法 → validate 也报错
    bad = copy.deepcopy(FIXTURE); bad["board"]["topology"]["edges"][0]["from"] = []
    (gdir / "game.json").write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    errs2, _ = validate_check_topology(b, "xiangqi")
    check("C.validate.bad_detected", bool(errs2), errs2)

    # run_validation 仍可运行（不因新校验崩溃）
    check("C.validate.run_validation_exists", hasattr(V, "run_validation"), "")


def t_legacy_no_topology():
    if check_board_topology is None:
        return
    # 无 topology/visual 的旧棋种必须零告警（零回归关键）
    e, w = check_board_topology(copy.deepcopy(BASE),
                                {"name": "无限制象棋", "width": 9, "height": 10})
    check("C.legacy.xiangqi_clean", not e and not w, (e, w))


def main() -> int:
    global FAIL
    for fn in (t_export_configs_passthrough, t_export_configs_no_topology,
               t_apply_derived_merge, t_manifest_identity,
               t_write_guard_drop, t_write_guard_real_fixtures, t_write_guard_dispatch,
               t_topology_valid, t_topology_illegal, t_validate_integration,
               t_legacy_no_topology):
        try:
            fn()
        except Exception as exc:
            import traceback
            FAIL += 1
            FAILS.append(f"{fn.__name__} 异常: {type(exc).__name__}: {exc}")
            print(f"  FAIL {fn.__name__} 异常: {exc}")
            traceback.print_exc()
    print(f"{PASS} passed, {FAIL} failed")
    for f in FAILS[:30]:
        print(" -", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
