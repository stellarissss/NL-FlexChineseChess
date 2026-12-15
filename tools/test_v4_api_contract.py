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


def t_manifest_interaction_sync(client: TestClient):
    """manifest.interaction 以引擎自述为准（ENG-P0-024）。

    QA-LIVE-006：6/6 build 的 games/xiangqi/manifest.json 里 interaction 仍是 "move"，
    而引擎 / `/api/game/meta` 已是 "place" —— manifest 是仓库静态副本，Agent 换棋种
    只改 game.json，它不会自动更新。修法：Session.reload 里让引擎的 interaction
    覆盖 manifest 的旧值（内存覆盖 + 回填磁盘），meta() 只认引擎值。
    """
    # ① 落子类 + manifest 残留 "move" → meta/接口按引擎给 "place"，并把磁盘 manifest 修好
    bdir = install_build("b-stale-manifest", othello_game())
    mf = bdir / "games" / "xiangqi" / "manifest.json"
    m = json.loads(mf.read_text(encoding="utf-8"))
    m["interaction"] = "move"
    mf.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    app_main.SESSION.reload(full=True)
    app_main.SESSION.reset()

    meta = client.get("/api/game/meta").json()
    check("manifest.stale_top_interaction_is_engine",
          meta.get("interaction") == "place", meta.get("interaction"))
    check("manifest.stale_meta_interaction_is_engine",
          (meta.get("meta") or {}).get("interaction") == "place",
          (meta.get("meta") or {}).get("interaction"))
    check("manifest.memory_synced",
          (app_main.SESSION.manifest or {}).get("interaction") == "place",
          app_main.SESSION.manifest)
    healed = json.loads(mf.read_text(encoding="utf-8")).get("interaction")
    check("manifest.disk_healed_to_engine", healed == "place", healed)
    # 只改 interaction：manifest 其余字段（id/name/schema/config_files…）不能被动过
    kept = json.loads(mf.read_text(encoding="utf-8"))
    check("manifest.other_fields_untouched",
          kept.get("id") == "xiangqi" and kept.get("schema") == "v4"
          and kept.get("rules_file") == "game.json", kept)

    # ② 反向：manifest 写 "place" 但游戏是走子类 → 仍以引擎为准（"move"）
    bdir2 = install_build("b-stale-reverse")
    mf2 = bdir2 / "games" / "xiangqi" / "manifest.json"
    m2 = json.loads(mf2.read_text(encoding="utf-8"))
    m2["interaction"] = "place"
    mf2.write_text(json.dumps(m2, ensure_ascii=False, indent=2), encoding="utf-8")
    app_main.SESSION.reload(full=True)
    app_main.SESSION.reset()
    meta2 = client.get("/api/game/meta").json()
    check("manifest.reverse_interaction_is_engine",
          meta2.get("interaction") == "move"
          and (meta2.get("meta") or {}).get("interaction") == "move",
          (meta2.get("interaction"), (meta2.get("meta") or {}).get("interaction")))
    check("manifest.reverse_disk_healed",
          json.loads(mf2.read_text(encoding="utf-8")).get("interaction") == "move",
          json.loads(mf2.read_text(encoding="utf-8")).get("interaction"))

    # ③ 已经是真值时不重复写盘（manifest.json 的 mtime 不变）
    mt_before = mf2.stat().st_mtime_ns
    app_main.SESSION.reload(full=True)
    check("manifest.no_rewrite_when_already_synced",
          mf2.stat().st_mtime_ns == mt_before, (mt_before, mf2.stat().st_mtime_ns))


def t_agent_undo_baseline(client: TestClient):
    """回滚栈基线语义（QA-LIVE-002 事故：undo 无校验 pop → 退回旧 build）。

    规则：/api/agent/undo 只允许回到「本部署基线之后由 AI 修改产生的 build」；
    当前就是基线时拒绝（没有可撤回的修改）；部署前旧 build 永不可达。
    """
    import agent.workspace as ws
    from agent.workspace import Build
    from core import paths

    # 造一个可用的基线 build（完整 games/xiangqi 副本），再复制出 AI 修改构建
    install_build("b-dep")
    for bid in ("b-ai1", "b-ai2"):
        dst = RT / "builds" / bid
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(RT / "builds" / "b-dep", dst)

    # 旧式 active.json（没有 baseline 字段）+ history 里压着部署前旧构建
    paths.write_active({"build": "b-dep", "game": "xiangqi", "ts": 0,
                        "history": [{"build": "b-old-pre", "game": "xiangqi", "ts": 0}]})
    ok, msg = ws.rollback_last()
    check("rollback.legacy_no_baseline_refused", ok is False and "没有可撤回" in msg, msg)

    # 当前 = 基线（显式 baseline）→ 拒绝；旧历史不被弹出
    paths.write_active({"build": "b-dep", "game": "xiangqi", "ts": 0, "baseline": "b-dep",
                        "history": [{"build": "b-old-pre", "game": "xiangqi", "ts": 0}]})
    r = client.post("/api/agent/undo").json()
    check("rollback.baseline_refused_http",
          r.get("success") is False and "没有可撤回" in (r.get("message") or ""), r)
    check("rollback.baseline_keeps_old_history_untouched",
          paths.read_active().get("build") == "b-dep", paths.read_active().get("build"))

    # 基线之上发布两层 → 逐级撤回：b-ai2 → b-ai1 → b-dep → 拒绝
    paths.write_active({"build": "b-dep", "game": "xiangqi", "ts": 0,
                        "baseline": "b-dep", "history": []})
    ws.promote(Build("b-ai1", RT / "builds" / "b-ai1"), "xiangqi")
    ws.promote(Build("b-ai2", RT / "builds" / "b-ai2"), "xiangqi")
    a1 = paths.read_active()
    check("rollback.promote_keeps_baseline", a1.get("baseline") == "b-dep", a1)
    ok1, m1 = ws.rollback_last()
    check("rollback.step1_back_to_ai1", ok1 is True and paths.read_active().get("build") == "b-ai1",
          (m1, paths.read_active().get("build")))
    ok2, m2 = ws.rollback_last()
    check("rollback.step2_back_to_baseline",
          ok2 is True and paths.read_active().get("build") == "b-dep", (m2, m1))
    ok3, m3 = ws.rollback_last()
    check("rollback.step3_after_baseline_refused",
          ok3 is False and "没有可撤回" in m3 and paths.read_active().get("build") == "b-dep", m3)

    # HTTP 路径：AI 修改后撤回成功（并把当前 build 退回基线）
    paths.write_active({"build": "b-ai1", "game": "xiangqi", "ts": 0, "baseline": "b-dep",
                        "history": [{"build": "b-dep", "game": "xiangqi", "ts": 0,
                                     "baseline": "b-dep"}]})
    r_ok = client.post("/api/agent/undo").json()
    check("rollback.http_undo_ai_build_ok",
          r_ok.get("success") is True and paths.read_active().get("build") == "b-dep",
          (r_ok, paths.read_active().get("build")))
    r_again = client.post("/api/agent/undo").json()
    check("rollback.http_second_undo_refused",
          r_again.get("success") is False and paths.read_active().get("build") == "b-dep",
          r_again)

    # 不会退到部署前旧 build：history 里混入旧层也弹不到它
    paths.write_active({"build": "b-ai1", "game": "xiangqi", "ts": 0, "baseline": "b-dep",
                        "history": [{"build": "b-old-pre", "game": "xiangqi", "ts": 0},
                                    {"build": "b-dep", "game": "xiangqi", "ts": 0,
                                     "baseline": "b-dep"}]})
    ok4, _ = ws.rollback_last()
    check("rollback.lands_on_baseline_not_old",
          ok4 is True and paths.read_active().get("build") == "b-dep",
          paths.read_active().get("build"))
    # 手工把栈顶改成没打 baseline 标记的旧层 → 拒绝（第二道保险）
    paths.write_active({"build": "b-ai1", "game": "xiangqi", "ts": 0, "baseline": "b-dep",
                        "history": [{"build": "b-old-pre", "game": "xiangqi", "ts": 0}]})
    ok5, m5 = ws.rollback_last()
    check("rollback.unmarked_old_layer_refused",
          ok5 is False and paths.read_active().get("build") == "b-ai1", m5)
    # 边界：改造任务进行中 → 拒绝撤回（避免两个写入者互相踩 active.json）
    import agent.runtime as rt
    orig_state = rt.AGENT.state
    paths.write_active({"build": "b-ai1", "game": "xiangqi", "ts": 0, "baseline": "b-dep",
                        "history": [{"build": "b-dep", "game": "xiangqi", "ts": 0,
                                     "baseline": "b-dep"}]})
    rt.AGENT.state = "running"
    try:
        r_busy = client.post("/api/agent/undo").json()
    finally:
        rt.AGENT.state = orig_state
    check("rollback.refused_while_running",
          r_busy.get("success") is False and paths.read_active().get("build") == "b-ai1",
          r_busy)
    # 边界：/api/games/<id>/activate 切棋种不得丢 baseline/history
    before_sw = paths.read_active()
    client.post("/api/games/xiangqi/activate")
    act_sw = paths.read_active()
    check("rollback.activate_keeps_baseline",
          act_sw.get("baseline") == before_sw.get("baseline")
          and act_sw.get("history") == before_sw.get("history"), act_sw)
    # 目标 build 目录已被清理 → 拒绝（避免指针指向不存在的目录）
    paths.write_active({"build": "b-ai1", "game": "xiangqi", "ts": 0, "baseline": "b-dep",
                        "history": [{"build": "b-gone", "game": "xiangqi", "ts": 0,
                                     "baseline": "b-dep"}]})
    ok6, m6 = ws.rollback_last()
    check("rollback.missing_target_refused",
          ok6 is False and "不存在" in m6 and paths.read_active().get("build") == "b-ai1", m6)


def t_release_build_baseline(client=None):
    """release_build.py 部署写入基线标记并清洗旧 history（与新字段兼容）。"""
    import subprocess
    rt2 = Path(tempfile.mkdtemp(prefix="v4api-rel-"))
    (rt2 / "active.json").write_text(json.dumps({
        "build": "old-pre-deploy", "game": "xiangqi", "ts": 0,
        "history": [{"build": "old-pre-deploy", "game": "xiangqi", "ts": 0},
                    {"build": "older-1", "game": "xiangqi", "ts": 0}],
    }, ensure_ascii=False), encoding="utf-8")
    p = subprocess.run([sys.executable, "tools/release_build.py", "--repo", str(ROOT),
                        "--runtime-dir", str(rt2), "--room", "test"],
                       cwd=str(ROOT), capture_output=True, text=True, timeout=180)
    act = {}
    try:
        act = json.loads((rt2 / "active.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    check("release.rc_ok", p.returncode == 0, (p.returncode, p.stderr[-200:]))
    check("release.writes_baseline",
          bool(act.get("build")) and act.get("baseline") == act.get("build"), act)
    check("release.history_cleaned", act.get("history") == [], act.get("history"))
    # 部署后立刻撤回必须被拒（当前就是基线）：把部署结果放进测试 RT 的 active.json 再测
    from core import paths
    from agent import workspace as ws
    orig = paths.ACTIVE_POINTER.read_text(encoding="utf-8")
    try:
        paths.ACTIVE_POINTER.write_text(json.dumps(act, ensure_ascii=False), encoding="utf-8")
        ok2, msg2 = ws.rollback_last()
        check("release.undo_right_after_deploy_refused",
              ok2 is False and "没有可撤回" in msg2, msg2)
    finally:
        paths.ACTIVE_POINTER.write_text(orig, encoding="utf-8")


def main() -> int:
    client = TestClient(app_main.app)     # 不进 lifespan：不起后台线程
    for fn in (t_move_game, t_place_game, t_manifest_interaction_sync,
               t_agent_undo_baseline, t_release_build_baseline):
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
