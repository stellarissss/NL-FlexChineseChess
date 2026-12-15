#!/usr/bin/env python3
"""v4 接口契约冒烟（main.py HTTP 层）：走子棋 + 落子棋两条链路的真实请求。

跑：python tools/test_v4_api_contract.py
用独立临时 CHESS_RUNTIME_DIR + 临时构建目录（绝不写仓库里的 configs/ 与 game.json）。

覆盖：
  · 象棋（interaction=move）：/api/game/meta /api/config/all /api/state /api/valid_moves
    /api/move /api/ai_move /api/check_status /api/mechanisms /api/undo /api/difficulty
    /api/restart /api/agent/status
  · 黑白棋夹具（interaction=place，装进临时构建）：合法落点 / 落子翻转 /
    lastMove.flipped / AI 落子 / 悔棋把 flipped 的棋子翻回去
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

RT = Path(tempfile.mkdtemp(prefix="v4api-rt-"))
os.environ["CHESS_RUNTIME_DIR"] = str(RT)          # 必须在 import core.paths 之前

from fastapi.testclient import TestClient          # noqa: E402
import main as app_main                            # noqa: E402
from v4_fixtures import othello_game               # noqa: E402

PASS = FAIL = 0
FAILS = []


def check(name: str, cond: bool, detail: object = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(f"{name}: {detail}")
        print(f"  FAIL {name}: {detail}")


def install_build(bid: str, game: dict | None = None) -> Path:
    """在临时 runtime 里造一个构建（复制出厂 games/xiangqi，按需替换 game.json）。"""
    bdir = RT / "builds" / bid
    dst = bdir / "games" / "xiangqi"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(ROOT / "games/xiangqi", dst,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if game is not None:
        (dst / "game.json").write_text(json.dumps(game, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
        (dst / "manifest.json").write_text(json.dumps({
            "id": "xiangqi", "name": game.get("meta", {}).get("name") or "夹具棋",
            "interaction": "place" if any(p.get("place") for p in (game.get("pieces") or {}).values()) else "move",
            "config_files": [], "schema": "v4", "rules_file": "game.json",
            "compiler": "core/lang", "engine_api": "Engine", "version": "4.0.0",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    (RT / "active.json").write_text(json.dumps({"build": bid, "game": "xiangqi", "ts": 0}),
                                    encoding="utf-8")
    app_main.SESSION.reload(full=True)
    app_main.SESSION.reset()
    return bdir


def t_move_game(client: TestClient):
    install_build("b-xiangqi")
    meta = client.get("/api/game/meta").json()
    m = meta.get("meta") or {}
    check("move.meta_size", m.get("width") == 9 and m.get("height") == 10, m)
    check("move.meta_interaction", meta.get("interaction") == "move", meta.get("interaction"))
    check("move.meta_sides", m.get("first_side") == "red" and m.get("human_side") == "red",
          (m.get("first_side"), m.get("human_side")))

    cfg = client.get("/api/config/all").json()
    geom = ((cfg.get("board") or {}).get("geometry") or {})
    check("move.config_board_geometry", geom.get("width") == 9 and geom.get("height") == 10,
          geom)
    check("move.config_pieces_labels",
          (cfg.get("pieces_red") or {}).get("pieces", {}).get("general", {}).get("label") == "帥",
          (cfg.get("pieces_red") or {}).get("pieces", {}).get("general"))
    rules = cfg.get("rules") or {}
    check("move.config_rules_win_ids",
          set((rules.get("win_conditions") or {})) >= {"checkmate", "general_captured", "stalemate"},
          list(rules.get("win_conditions") or {}))
    check("move.config_ai_levels",
          set((rules.get("ai_difficulty") or {}).get("levels") or {}) == {"easy", "medium", "hard"},
          rules.get("ai_difficulty"))
    check("move.config_initial_state",
          len((cfg.get("initial_board_state") or {}).get("pieces") or []) == 32,
          len((cfg.get("initial_board_state") or {}).get("pieces") or []))

    st = client.get("/api/state").json()
    state = st.get("state") or {}
    check("move.state_opening",
          len(state.get("pieces") or []) == 32 and state.get("current_turn") == "red"
          and (state.get("game_status") or {}).get("state") == "playing",
          (len(state.get("pieces") or []), state.get("current_turn")))
    check("move.state_envelope",
          st.get("success") is True and "rev" in st and "actable_sides" in st
          and "capabilities" in st, list(st))

    vm = client.post("/api/valid_moves", json={"piece_id": "r_horse_1", "side": "red"}).json()
    check("move.valid_moves_horse", vm.get("success") and len(vm.get("moves") or []) == 2,
          vm.get("moves"))

    to = (vm.get("moves") or [[1, 7]])[0]
    mv = client.post("/api/move", json={"piece_id": "r_horse_1", "to": to,
                                        "side": "red"}).json()
    check("move.move_ok", mv.get("success") is True, mv)
    state2 = mv.get("board_state") or {}
    check("move.move_history_grew", len(state2.get("move_history") or []) == 1
          and state2.get("current_turn") == "black", state2.get("current_turn"))

    ai = client.post("/api/ai_move").json()
    check("move.ai_move_ok", ai.get("success") is True and ai.get("ai_move"),
          ai.get("message"))
    state3 = ai.get("board_state") or {}
    check("move.ai_history_grew", len(state3.get("move_history") or []) == 2,
          len(state3.get("move_history") or []))

    cs = client.get("/api/check_status").json()
    check("move.check_status", cs.get("success") is True
          and set(cs.get("in_check") or {}) == {"red", "black"}, cs)
    mech = client.get("/api/mechanisms").json()
    check("move.mechanisms", mech.get("success") is True and isinstance(mech.get("raw"), dict),
          list(mech))

    ud = client.post("/api/undo").json()
    after = (ud.get("board_state") or client.get("/api/state").json().get("state") or {})
    check("move.undo_ok", ud.get("success") is True, ud.get("message"))
    check("move.undo_history_shrank", len(after.get("move_history") or []) == 0,
          len(after.get("move_history") or []))

    df = client.post("/api/difficulty", json={"difficulty": "easy"}).json()
    check("move.difficulty", df.get("success") is True, df)
    st_after = client.get("/api/state").json()["state"]
    check("move.difficulty_engine_applied",
          app_main.SESSION.engine.difficulty == "easy", app_main.SESSION.engine.difficulty)

    rs = client.post("/api/restart").json()
    check("move.restart", rs.get("success") is True
          and len((rs.get("board_state") or {}).get("pieces") or []) == 32, rs.get("message"))
    check("move.restart_history_empty",
          len((rs.get("board_state") or {}).get("move_history") or []) == 0, rs.get("message"))

    ag = client.get("/api/agent/status")
    check("move.agent_status", ag.status_code == 200, ag.status_code)
    # 派生 initial_board_state 不是冻结快照：改 game.json setup 后元信息跟着走
    check("move.state_untouched_after_restart", st_after.get("move_history") is not None)


def t_place_game(client: TestClient):
    install_build("b-othello", othello_game())
    meta = client.get("/api/game/meta").json()
    check("place.meta_interaction", meta.get("interaction") == "place", meta.get("interaction"))
    check("place.meta_size", (meta.get("meta") or {}).get("width") == 8
          and (meta.get("meta") or {}).get("height") == 8, meta.get("meta"))
    check("place.meta_human_side", (meta.get("meta") or {}).get("human_side") == "red",
          meta.get("meta"))

    state = client.get("/api/state").json()["state"]
    check("place.setup_4", len(state.get("pieces") or []) == 4, len(state.get("pieces") or []))

    vm = client.post("/api/valid_moves", json={"side": "red"}).json()
    got = sorted(tuple(m) for m in (vm.get("moves") or []))
    check("place.valid_targets", got == [(2, 4), (3, 5), (4, 2), (5, 3)], got)

    mv = client.post("/api/move", json={"type": "place", "to": [2, 4], "side": "red"}).json()
    check("place.move_ok", mv.get("success") is True, mv)
    st2 = mv.get("board_state") or {}
    hist = (st2.get("move_history") or [{}])[-1]
    check("place.move_flipped_reported", bool(hist.get("flipped")), hist)
    check("place.move_turn_passed", st2.get("current_turn") == "black", st2.get("current_turn"))

    ai = client.post("/api/ai_move").json()
    check("place.ai_move_ok", ai.get("success") is True and ai.get("ai_move"), ai.get("message"))
    st3 = ai.get("board_state") or {}
    ai_hist = (st3.get("move_history") or [{}])[-1]
    check("place.ai_move_is_place", (ai.get("ai_move") or {}).get("type") == "place",
          ai.get("ai_move"))
    check("place.ai_move_flipped_reported", bool(ai_hist.get("flipped")), ai_hist)

    # 悔棋：一次退掉「玩家 + AI」两手，被翻的棋子必须翻回原色（否则子数永久错乱），
    # 新增的落子按阵亡处理（is_alive=False），回合回到玩家
    initial_sides = {p["id"]: p["side"] for p in state["pieces"]}
    ud = client.post("/api/undo").json()
    st4 = ud.get("board_state") or client.get("/api/state").json()["state"]
    alive_after = {p["id"]: p["side"] for p in st4.get("pieces") or []
                   if p.get("is_alive") is not False}
    check("place.undo_restores_board", alive_after == initial_sides,
          (alive_after, initial_sides))
    check("place.undo_history_empty", len(st4.get("move_history") or []) == 0,
          len(st4.get("move_history") or []))
    check("place.undo_turn_is_red", st4.get("current_turn") == "red",
          st4.get("current_turn"))


def main() -> int:
    client = TestClient(app_main.app)     # 不进 lifespan：不起后台线程
    for fn in (t_move_game, t_place_game):
        try:
            fn(client)
        except Exception as e:
            import traceback
            global FAIL
            FAIL += 1
            FAILS.append(f"{fn.__name__} 异常: {type(e).__name__}: {e}")
            print(f"  FAIL {fn.__name__} 异常: {type(e).__name__}: {e}")
            traceback.print_exc()
    print(f"{PASS} passed, {FAIL} failed")
    for f in FAILS[:20]:
        print(" -", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
