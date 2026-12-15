#!/usr/bin/env python3
"""v2 configs → v3 game.json 语义迁移（手册 §19.3，仅本次例外）。

安全铁律：
  · 生产 games/<game>/game.json 只读；本脚本绝不覆盖它。
  · 默认只做 dry-run；写文件必须显式 --output，且目标不得是生产 SSOT。
  · --verify 在临时目录取 HEAD(c97d376) 的 v2 RuleEngine 做开局走法对照，
    不改工作区、不 stash、不 commit。

用法：
  python tools/migrate_v2_to_v3.py --dry-run
  python tools/migrate_v2_to_v3.py --output /tmp/migrated/game.json --verify
"""
from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BASELINE_REF = "c97d376"          # R2/R1 共同基线（v2 最后提交）
HEAD_CONFIGS = Path("games/xiangqi/configs")
HEAD_STATE = HEAD_CONFIGS / "initial/board_state.json"
PROD_GAME = ROOT / "games/xiangqi/game.json"

_SHOW_CACHE: Dict[str, Optional[str]] = {}


# ── 只读工具 ────────────────────────────────────────────────────────────
def git_show(rel: str, ref: str = BASELINE_REF) -> Optional[str]:
    """从基线提交读取文件内容（只读，不改工作区）。"""
    key = f"{ref}:{rel}"
    if key in _SHOW_CACHE:
        return _SHOW_CACHE[key]
    p = subprocess.run(["git", "-C", str(ROOT), "show", f"{ref}:{rel}"],
                       capture_output=True, text=True)
    out = p.stdout if p.returncode == 0 else None
    _SHOW_CACHE[key] = out
    return out


def git_show_json(rel: str, ref: str = BASELINE_REF) -> Optional[dict]:
    text = git_show(rel, ref)
    return json.loads(text) if text else None


def read_json(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ── 条件 / 走法映射（v2 裸键 → v3 cond.* / kind.*）──────────────────────
def norm_condition(raw: Any) -> Any:
    """v2 {"crossed_river":...} / {"not":{"crossed_river":...}} → cond.*。"""
    if not isinstance(raw, dict):
        return raw
    if len(raw) != 1:
        return {("cond.all" if set(raw) == {"and"} else k): v for k, v in raw.items()}
    key, value = next(iter(raw.items()))
    logical = {"and": "cond.all", "or": "cond.any", "not": "cond.not",
               "cond.all": "cond.all", "cond.any": "cond.any", "cond.not": "cond.not"}
    name = logical.get(key, key if key.startswith("cond.") else "cond." + key)
    if isinstance(value, dict) and "conditions" in value:
        return {name: {"conditions": [norm_condition(c) for c in value["conditions"]]}}
    if isinstance(value, dict) and name in ("cond.not", "cond.all", "cond.any"):
        return {name: {"conditions": [norm_condition(value)]}}
    if isinstance(value, dict) and name == "cond.in_region":
        return {name: dict(value)}                    # pos/region 原样
    if isinstance(value, dict):
        return {name: {k: (norm_condition(v) if k == "where" else v)
                       for k, v in value.items()}}
    return {name: value}


def norm_conditions(raw: Any) -> List[Any]:
    if not isinstance(raw, list):
        return []
    return [norm_condition(c) for c in raw]


def norm_move(raw: dict) -> dict:
    """v2 move 条目 → v3 规范化原语对象；$forward → move.forward。"""
    raw = copy.deepcopy(raw)
    kind = str(raw.get("kind") or "")
    if kind not in ("jump", "ray"):
        if kind in ("pattern", "teleport", "place_empty"):
            kind = "move." + kind
        else:
            raise ValueError(f"未知 v2 走法 kind: {kind!r}")
    else:
        kind = "move." + kind
    params: Dict[str, Any] = {}
    for k, v in raw.items():
        if k in ("kind", "where", "when", "if", "then"):
            continue
        if k == "to" and v == "$forward":
            return {"move.forward": {"steps": 1}}
        params[k] = v
    where = raw.get("where") or raw.get("when") or []
    if where:
        params["when"] = norm_conditions(where)
    return {kind: params}


# ── 主映射（手册 §19.3 表逐行落地）──────────────────────────────────────
def migrate(configs_dir: Path, state_path: Path) -> Dict[str, Any]:
    board = read_json(Path(configs_dir) / "board.json")
    rules = read_json(Path(configs_dir) / "rules.json")
    red = read_json(Path(configs_dir) / "pieces_red.json")
    black = read_json(Path(configs_dir) / "pieces_black.json")
    ui = read_json(Path(configs_dir) / "ui_config.json")
    state = read_json(state_path)

    geom = board.get("geometry") or {}
    width, height = int(geom.get("width", 9)), int(geom.get("height", 10))
    river_line = int(geom.get("river_line", 5))

    # board.json.geometry → size / palaces / regions
    palaces = {}
    for side, cfg in (geom.get("palace") or {}).items():
        rect = cfg.get("rect")
        if not rect and cfg.get("top_left") and cfg.get("bottom_right"):
            rect = [cfg["top_left"], cfg["bottom_right"]]
        palaces[side] = {"rect": rect}
    regions = {}
    for name, cfg in (geom.get("regions") or {}).items():
        r = {"rect": cfg["rect"]} if "rect" in cfg else {}
        if "y_range" in cfg:
            r["rows"] = list(cfg["y_range"])
        if "x_range" in cfg:
            r["cols"] = list(cfg["x_range"])
        if "cells" in cfg:
            r["cells"] = cfg["cells"]
        regions[name] = r

    # board.appearance + ui_config.theme → board.appearance（合并）
    appearance = copy.deepcopy(board.get("appearance") or {})
    theme = ui.get("theme") or {}
    appearance["river"] = dict(appearance.get("river") or {})
    river_text = (theme.get("board") or {}).get("river_text")
    if river_text:
        appearance["river"]["text"] = river_text
    for key in ("pieces", "highlight"):
        if key in theme:
            appearance[key] = copy.deepcopy(theme[key])
    layout = copy.deepcopy(ui.get("layout") or {})
    if layout:
        appearance["layout"] = {**(appearance.get("layout") or {}), **layout}

    # pieces_red + pieces_black → 红黑合一的 pieces（labels 按阵营派生）
    pieces: Dict[str, Any] = {}
    for ptype in sorted(set(red.get("pieces") or {}) | set(black.get("pieces") or {})):
        rdef = (red.get("pieces") or {}).get(ptype) or {}
        bdef = (black.get("pieces") or {}).get(ptype) or {}
        entry: Dict[str, Any] = {
            "labels": {
                "red": rdef.get("label") or rdef.get("name") or ptype,
                "black": bdef.get("label") or bdef.get("name") or ptype,
            },
            "moves": [norm_move(m) for m in (rdef.get("moves") or [])],
        }
        attrs = {**(rdef.get("attributes") or {}), **(bdef.get("attributes") or {})}
        if (rdef.get("is_king") or bdef.get("is_king")):
            attrs["is_king"] = True
        if attrs:
            entry["attributes"] = attrs
        for extra in ("value", "modifiers", "display", "description"):
            v = rdef.get(extra, bdef.get(extra))
            if v is not None:
                entry[extra] = copy.deepcopy(v)
        pieces[ptype] = entry

    # initial/board_state.json → setup.pieces
    setup_pieces = []
    for p in state.get("pieces") or []:
        item = {"id": p["id"], "type": p["type"], "side": p["side"],
                "position": list(p["position"])}
        for extra in ("name", "is_alive", "custom_properties", "overrides"):
            if extra in p:
                item[extra] = copy.deepcopy(p[extra])
        setup_pieces.append(item)

    # rules.json.turn_rules / win_conditions / special_rules / ai_difficulty
    tr = rules.get("turn_rules") or {}
    first = tr.get("first_player") or "red"
    order = [first] + [s for s in ("red", "black") if s != first]
    turn = {
        "order": order, "first": first,
        "action_points": {"per_turn": 1, "random": None, "allow_zero": False},
        "rules": [
            {"kind": "turn.alternating", "order": order, "first": first},
            {"kind": "turn.action_points", "per_turn": 1, "allow_zero": False},
        ],
    }

    win: List[dict] = []
    wcs = rules.get("win_conditions") or {}
    if "checkmate" in wcs:
        c = wcs["checkmate"]
        win.append({"id": "checkmate", "display": c.get("display_name", "将死对方"),
                    "priority": c.get("priority", 1), "for": "$side",
                    "achieve": {"pattern": "checkmate", "side": "$opponent"}})
    if "general_captured" in wcs:
        c = wcs["general_captured"]
        win.append({"id": "general_captured", "display": c.get("display_name", "吃掉对方将帅"),
                    "priority": c.get("priority", 2), "for": "$side",
                    "achieve": {"pattern": "eliminate",
                                "select": {"select": "pieces",
                                           "where": [{"cond.is_type": {"type": "general"}}]},
                                "of_side": "$opponent"}})
    if "stalemate" in wcs:
        c = wcs["stalemate"]
        win.append({"id": "stalemate", "display": c.get("display_name", "困毙对方"),
                    "priority": c.get("priority", 3), "for": "$side",
                    "achieve": {"pattern": "stalemate", "side": "$opponent"}})
    win.sort(key=lambda e: e.get("priority", 99))

    special = rules.get("special_rules") or {}
    mechanisms = [
        {"id": "self_check_guard", "kind": "mech.self_check_guard",
         "enabled": bool((special.get("self_check") or {}).get("enabled", True))},
        {"id": "flying_general", "kind": "mech.flying_general",
         "enabled": bool((special.get("flying_general") or {}).get("enabled", True))},
    ]
    ai = copy.deepcopy(rules.get("ai_difficulty") or {})
    ai.setdefault("human_side", "red")

    return {
        "_schema": "v3.0",
        "meta": {
            "name": "无限制象棋",
            "description": "由 v2 configs 按手册 §19.3 语义映射而来（迁移预览）",
            "version": "3.0.0",
            "source": {"configs": str(configs_dir), "initial_state": str(state_path),
                       "baseline_ref": BASELINE_REF},
        },
        "board": {
            "size": [width, height],
            "river": {"enabled": True, "between_rows": [river_line - 1, river_line],
                      "text": river_text or "楚 河          漢 界"},
            "palaces": palaces,
            "regions": regions,
            "appearance": appearance,
        },
        "pieces": pieces,
        "setup": {"pieces": setup_pieces},
        "turn": turn,
        "goal": {"win": win, "lose": [], "draw": []},
        "mechanisms": mechanisms,
        "effects": [],
        "ai": ai,
    }


# ── 旧引擎对照（--verify）───────────────────────────────────────────────
def load_head_rule_engine():
    """从基线提交（固定 ref = BASELINE_REF，不随 HEAD 前进而失效）加载 v2 RuleEngine。

    ENG-P0-007 起 games/xiangqi/rule_engine.py 已从工作区/HEAD 删除，
    只能从历史提交 c97d376 取；本函数用的正是这个固定 ref。
    """
    import types
    text = git_show("games/xiangqi/rule_engine.py")
    if text is None:
        return None, f"{BASELINE_REF} 中找不到 rule_engine.py"
    mod = types.ModuleType("v2_rule_engine_baseline")
    try:
        exec(compile(text, f"{BASELINE_REF}:games/xiangqi/rule_engine.py", "exec"),
             mod.__dict__)
    except Exception as e:                            # pragma: no cover
        return None, f"加载 v2 RuleEngine 失败: {e}"
    return mod.RuleEngine, ""


def verify(migrated: dict, configs_dir: Path, state_path: Path) -> Dict[str, Any]:
    from core.compiler import compile_game
    sys.path.insert(0, str(ROOT / "games/xiangqi"))
    try:
        from v3 import PrimitiveVM                    # noqa: E402
    except Exception as e:
        # ENG-P0-007：games/xiangqi/v3/（原生 v3 运行时）已随 v4 清理删除。
        # 本函数只服务历史存档；等价核对请用 tools/verify_v2_baseline.py。
        return {"ok": False,
                "reason": f"v3 运行时已删除（v4 起由 tools/verify_v2_baseline.py 取代）：{e}"}

    result = compile_game(migrated, "xiangqi")
    if not result.ok:
        return {"ok": False, "reason": "迁移产物编译失败", "errors": result.errors}
    vm = PrimitiveVM(result.compiled)

    cls, err = load_head_rule_engine()
    if cls is None:
        return {"ok": False, "reason": err}
    head_board = git_show_json(str(HEAD_CONFIGS / "board.json")) or read_json(configs_dir / "board.json")
    head_red = git_show_json(str(HEAD_CONFIGS / "pieces_red.json")) or read_json(configs_dir / "pieces_red.json")
    head_black = git_show_json(str(HEAD_CONFIGS / "pieces_black.json")) or read_json(configs_dir / "pieces_black.json")
    head_rules = git_show_json(str(HEAD_CONFIGS / "rules.json")) or read_json(configs_dir / "rules.json")
    v2 = cls(head_board, head_red, head_black, head_rules)

    state = vm.new_state_from_setup()
    diffs: List[dict] = []
    compared = 0
    for p in state["pieces"]:
        old = sorted(tuple(m) for m in v2.get_valid_moves(p, state))
        new = sorted(tuple(m) for m in vm.get_valid_moves(p, state))
        compared += 1
        if old != new:
            diffs.append({"piece": p["id"], "v2": old, "v3": new})
    flags = {}
    for side in ("red", "black"):
        flags[side] = {
            "in_check": [bool(v2.is_in_check(side, state)), bool(vm.is_in_check(side, state))],
            "checkmate": [bool(v2.is_checkmate(side, state)), bool(vm.is_checkmate(side, state))],
        }
    winner = [v2.is_general_captured(state), vm.is_general_captured(state)]
    return {
        "ok": not diffs and winner[0] == winner[1]
              and all(f["in_check"][0] == f["in_check"][1] and
                      f["checkmate"][0] == f["checkmate"][1] for f in flags.values()),
        "pieces_compared": compared,
        "move_diffs": diffs,
        "flags": flags,
        "general_captured": winner,
        "baseline_ref": BASELINE_REF,
    }


# ── CLI ──────────────────────────────────────────────────────────────────
def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--configs-dir", default=str(ROOT / "games/xiangqi/configs"))
    ap.add_argument("--initial-state", default=str(ROOT / "games/xiangqi/configs/initial/board_state.json"))
    ap.add_argument("--output", help="迁移结果写入路径（禁止指向生产 game.json）")
    ap.add_argument("--dry-run", action="store_true", help="只打印映射预览，不写任何文件")
    ap.add_argument("--verify", action="store_true", help="与 HEAD 基线旧引擎做开局走法对照")
    ap.add_argument("--game-id", default="xiangqi")
    args = ap.parse_args(argv)

    configs = Path(args.configs_dir).resolve()
    state = Path(args.initial_state).resolve()
    migrated = migrate(configs, state)

    if args.output:
        out = Path(args.output).resolve()
        if out == PROD_GAME.resolve():
            ap.error("拒绝覆盖生产 SSOT：games/xiangqi/game.json。请用临时输出路径。")
        if str(ROOT) in str(out.parent) and out.parent == ROOT / "games/xiangqi":
            ap.error("拒绝写入生产 games/xiangqi/ 目录。")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(migrated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[write] 迁移产物已写入 {out}（生产 game.json 未改动）")
    elif not args.dry_run and not args.verify:
        ap.error("请指定 --dry-run、--output 或 --verify（默认绝不写文件）。")

    if args.dry_run:
        summary = {
            "board.size": migrated["board"]["size"],
            "pieces": list(migrated["pieces"]),
            "setup.pieces": len(migrated["setup"]["pieces"]),
            "goal.win": [e["id"] for e in migrated["goal"]["win"]],
            "mechanisms": [m["kind"] for m in migrated["mechanisms"]],
            "turn.order": migrated["turn"]["order"],
            "ai.difficulty": migrated["ai"].get("difficulty"),
            "output": str(Path(args.output).resolve()) if args.output else "(未写文件)",
        }
        print("[dry-run] 映射预览摘要：\n" + json.dumps(summary, ensure_ascii=False, indent=2))
        print("[dry-run] 完整映射：\n" + json.dumps(migrated, ensure_ascii=False, indent=2))

    rc = 0
    if args.verify:
        rep = verify(migrated, configs, state)
        print("[verify] " + json.dumps(rep, ensure_ascii=False, indent=2))
        rc = 0 if rep.get("ok") else 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
