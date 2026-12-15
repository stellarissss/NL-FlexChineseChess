#!/usr/bin/env python3
"""v4 回归套件 + R2 基线复核（HEAD c97d376）。

跑：python tools/test_v3_regression.py
只读工作区；HEAD 基线用 git archive 解到临时目录，不 stash / 不 checkout /
不 commit / 不改生产 configs。

覆盖：
  · tools/selftest.py（v4 SSOT 冒烟）
  · cache_pool/tests/
  · tools/test_piece_defs.py
  · tools/regress_freedom.py
  · tools/test_v4_kernel.py（内核算子 + defs 单测）
  · tools/test_v4_games.py（五子棋/黑白棋/斗兽棋 通用性判例）
  · tools/test_v3_acceptance.py（A1–A10 等价覆盖 + 性能门禁）
  · tools/test_adopt_layout.py（当前树）与 HEAD(c97d376) 基线对照 → R2
  · tools/verify_v2_baseline.py（v2 基线引擎 ↔ v4 SSOT 等价）
  · migrate_v2_to_v3.py 写保护（v3 映射已降级为历史存档，见报告）
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
BASE_REF = "c97d376"
# R2 从「失败项对照」改为「行为对照」：adopt_initial_layout 的设计语义就是
# 「按新布局搬棋子」（作弊语义，见 core/state.hot_merge 注释），旧断言
# 「既有棋子位置一个没动」与设计相反，HEAD 基线与当前树都会失败 —— 那是
# **测试口径错**，不是回归。ENG-P0-007 已把断言改成「按新布局就位」，
# 于是这里判 PASS 的条件变成「两边都按新布局搬子」，不再把失败当预期。
ADOPT_RE = re.compile(r"adopt(?:\([^)]*\))?: (\{.*?\})")


def run(cmd: List[str], cwd: Path, env: Optional[dict] = None,
        timeout: int = 300) -> Tuple[int, str, str]:
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run(cmd, cwd=str(cwd), env=e, capture_output=True,
                       text=True, timeout=timeout)
    return p.returncode, p.stdout or "", p.stderr or ""


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_bool(rows: List[Tuple[str, str, str]], name: str, ok: bool,
               evidence: str) -> None:
    rows.append((name, "PASS" if ok else "FAIL", evidence))


def adopt_failures(output: str) -> List[str]:
    return re.findall(r"^\s*FAIL\s+(\S+)", output, flags=re.M)


def adopt_results(output: str) -> List[dict]:
    """把测试打印的 `adopt: {...}`（Python dict repr）解析成 dict 列表。"""
    out: List[dict] = []
    for raw in ADOPT_RE.findall(output):
        txt = raw.strip()
        if not txt:
            continue
        try:
            out.append(json.loads(txt))
        except Exception:
            try:
                val = ast.literal_eval(txt)
            except Exception:
                continue
            if isinstance(val, dict):
                out.append(val)
    return out


def main() -> int:
    rows: List[Tuple[str, str, str]] = []
    tmp = Path(tempfile.mkdtemp(prefix="v3qa-regression-"))

    # 1. selftest
    rc, out, err = run([sys.executable, "tools/selftest.py", str(ROOT), "xiangqi", "60"], ROOT)
    try:
        payload = json.loads(out.strip().splitlines()[-1])
        selftest_ok = rc == 0 and bool(payload.get("ok")) and not payload.get("errors")
        selftest_ev = f"rc={rc} ok={payload.get('ok')} errors={len(payload.get('errors') or [])}"
    except Exception as ex:
        selftest_ok, selftest_ev = False, f"rc={rc} 解析失败 {ex} stderr={err[-200:]}"
    parse_bool(rows, "selftest", selftest_ok, selftest_ev)

    # 2. cache_pool tests
    rc, out, err = run([sys.executable, "-m", "pytest", "cache_pool/tests", "-q"], ROOT)
    m = re.search(r"(\d+) passed", out)
    cache_ok = rc == 0 and bool(m) and "failed" not in out
    parse_bool(rows, "cache_pool/tests", cache_ok,
               f"rc={rc} {m.group(0) if m else out.strip()[-120:]}")

    # 3. test_piece_defs
    rc, out, err = run([sys.executable, "tools/test_piece_defs.py"], ROOT)
    m = re.search(r"(\d+) passed, (\d+) failed", out)
    piece_ok = rc == 0 and bool(m) and m.group(2) == "0"
    parse_bool(rows, "test_piece_defs", piece_ok,
               f"rc={rc} {m.group(0) if m else out.strip()[-120:]}")

    # 4. regress_freedom
    rc, out, err = run([sys.executable, "tools/regress_freedom.py"], ROOT)
    freedom_ok = rc == 0 and "全部符合预期" in out
    parse_bool(rows, "regress_freedom", freedom_ok,
               f"rc={rc} {out.strip().splitlines()[-1][:120] if out.strip() else err[-120:]}")

    # 4b. v4 内核 / defs 单测
    rc, out, err = run([sys.executable, "tools/test_v4_kernel.py"], ROOT, timeout=420)
    m = re.search(r"(\d+) passed, (\d+) failed", out)
    kernel_ok = rc == 0 and bool(m) and m.group(2) == "0"
    parse_bool(rows, "test_v4_kernel", kernel_ok,
               f"rc={rc} {m.group(0) if m else out.strip()[-120:]}")

    # 4c. v4 通用性判例（五子棋 / 黑白棋 / 斗兽棋）
    rc, out, err = run([sys.executable, "tools/test_v4_games.py"], ROOT, timeout=420)
    m = re.search(r"(\d+) passed, (\d+) failed", out)
    games_ok = rc == 0 and bool(m) and m.group(2) == "0"
    parse_bool(rows, "test_v4_games", games_ok,
               f"rc={rc} {m.group(0) if m else out.strip()[-120:]}")

    # 4d. A1–A10 验收判例 + 性能门禁
    rc, out, err = run([sys.executable, "tools/test_v3_acceptance.py"], ROOT, timeout=420)
    m = re.search(r"汇总：PASS=(\d+) PARTIAL=(\d+) FAIL=(\d+)", out)
    acc_ok = rc == 0 and bool(m) and m.group(3) == "0" and m.group(2) == "0"
    parse_bool(rows, "test_v3_acceptance", acc_ok,
               f"rc={rc} {m.group(0) if m else out.strip()[-120:]}")

    # 4e. 上下文笔记机制（P0-C）
    rc, out, err = run([sys.executable, "tools/test_v4_context_notes.py"], ROOT, timeout=300)
    m = re.search(r"(\d+) passed, (\d+) failed", out)
    notes_ok = rc == 0 and bool(m) and m.group(2) == "0"
    parse_bool(rows, "test_v4_context_notes", notes_ok,
               f"rc={rc} {m.group(0) if m else out.strip()[-120:]}")

    # 4f. main.py HTTP 契约冒烟（走子棋 + 落子棋）
    rc, out, err = run([sys.executable, "tools/test_v4_api_contract.py"], ROOT, timeout=420)
    m = re.search(r"(\d+) passed, (\d+) failed", out)
    api_ok = rc == 0 and bool(m) and m.group(2) == "0"
    parse_bool(rows, "test_v4_api_contract", api_ok,
               f"rc={rc} {m.group(0) if m else out.strip()[-120:]}")

    # 4g. AI 性能门禁（每步 < 1s；轻量 4 步）
    rc, out, err = run([sys.executable, "tools/bench_v4_ai.py", "--plies", "4"],
                       ROOT, timeout=420)
    bench_ok = rc == 0 and "超过 1s 的项：无" in out
    parse_bool(rows, "bench_v4_ai(<1s)", bench_ok,
               f"rc={rc} {[ln for ln in out.splitlines() if ln.startswith(('easy','medium','hard'))][:1]}")

    # 5. 当前树 adopt_layout
    cur_rt = tmp / "rt-current"
    cur_rt.mkdir(parents=True, exist_ok=True)
    rc, cur_out, cur_err = run([sys.executable, "tools/test_adopt_layout.py"], ROOT,
                               env={"CHESS_RUNTIME_DIR": str(cur_rt)}, timeout=420)
    cur_fails = adopt_failures(cur_out)
    cur_res = adopt_results(cur_out)
    cur_ok = rc == 0 and cur_fails == []
    parse_bool(rows, "adopt_layout(当前)", cur_ok,
               f"rc={rc} 失败项={cur_fails}；adopt 次数={len(cur_res)}"
               + (f"；{cur_res[0]}" if cur_res else ""))

    # 6. R2：HEAD(c97d376) 基线复现（git archive → 临时目录）
    #    HEAD 的 test_adopt_layout.py 里那行断言仍是旧口径（「既有棋子位置
    #    一个没动」），它跟 adopt 的设计语义相反，所以 HEAD 自己也会在那行报
    #    FAIL —— 这不是回归，是测试口径错。故 R2 只比对**行为**：基线是否
    #    同样把存活棋子按新布局搬位（repositioned/moved > 0）。行为一致 ⇒
    #    当前树改的只是断言口径，语义与基线一致。
    head_root = tmp / "head-baseline"
    head_root.mkdir(parents=True, exist_ok=True)
    arch = subprocess.run(["git", "-C", str(ROOT), "archive", BASE_REF],
                          capture_output=True)
    untar = subprocess.run(["tar", "-x", "-C", str(head_root)], input=arch.stdout,
                           capture_output=True)
    head_fails: List[str] = []
    if arch.returncode != 0 or untar.returncode != 0:
        head_ok = False
        head_ev = "git archive 失败"
    else:
        head_rt = head_root / "rt"
        head_rt.mkdir(parents=True, exist_ok=True)
        rc_h, head_out, head_err = run(
            [sys.executable, str(head_root / "tools/test_adopt_layout.py")],
            head_root,
            env={"CHESS_CODE_ROOT": str(head_root), "CHESS_RUNTIME_DIR": str(head_rt)},
            timeout=420)
        head_fails = adopt_failures(head_out)
        head_res = adopt_results(head_out)
        head_shift = sum(int(r.get("repositioned") or 0) + int(r.get("moved") or 0)
                         for r in head_res)
        head_ok = bool(head_res) and all(r.get("ok") is True for r in head_res) \
            and head_shift > 0
        head_ev = (f"ref={BASE_REF} rc={rc_h} adopt 次数={len(head_res)} "
                   f"搬子合计={head_shift}（按新布局搬子）；"
                   f"HEAD 旧断言失败项={head_fails}（口径已修正）")
        rows.append(("R2-HEAD基线", "PASS" if head_ok else "FAIL", head_ev))
    cur_shift = sum(int(r.get("repositioned") or 0) + int(r.get("moved") or 0)
                    for r in cur_res)
    r2_verdict = ("与基线语义一致（两边都按新布局搬子，非本轮引入）"
                  if head_ok and cur_ok else "无法证明与基线一致")
    rows.append(("R2-归因", "PASS" if head_ok and cur_ok else "FAIL",
                 f"当前 失败项={cur_fails} 搬子合计={cur_shift}；"
                 f"HEAD 搬子合计见上行；结论={r2_verdict}"))

    # 7. v2 基线（HEAD c97d376 RuleEngine）↔ 当前 v4 SSOT 等价校验
    #    （取代旧 `migrate_v2_to_v3.py --verify`：v3 schema 映射产物在 v4 下不可编译）
    rc, out, err = run([sys.executable, "tools/verify_v2_baseline.py", "--plies", "12"],
                       ROOT, timeout=420)
    try:
        rep = json.loads(out)
        verify_ok = rc == 0 and bool(rep.get("ok")) and rep.get("diff_count") == 0
        verify_ev = (f"rc={rc} ok={rep.get('ok')} 对照子数={rep.get('pieces_compared')} "
                     f"手数={rep.get('plies_played')} diff={rep.get('diff_count')}")
    except Exception as ex:
        verify_ok, verify_ev = False, f"rc={rc} 解析失败 {ex} {err[-160:]}"
    parse_bool(rows, "verify_v2_baseline", verify_ok, verify_ev)

    # 8. migrate_v2_to_v3.py 写保护（v3 映射已降级为历史存档，只保留安全护栏）
    prod = ROOT / "games/xiangqi/game.json"
    before = digest(prod)
    outpath = tmp / "migrated/game.json"
    rc, out, err = run([sys.executable, "tools/migrate_v2_to_v3.py",
                        "--output", str(outpath)], ROOT)
    after = digest(prod)
    safety_ok = rc == 0 and outpath.is_file() and before == after
    # 反向：显式写生产路径必须被拒
    rc2, _, err2 = run([sys.executable, "tools/migrate_v2_to_v3.py",
                        "--output", str(prod)], ROOT)
    guard_ok = rc2 != 0 and "拒绝覆盖生产 SSOT" in err2 and digest(prod) == before
    parse_bool(rows, "migrate 写保护", safety_ok and guard_ok,
               f"临时输出 rc={rc} 存在={outpath.is_file()}；生产 hash {before[:12]}→{after[:12]}；"
               f"指向生产路径被拒 rc={rc2}")

    # ── 输出 ──
    print("=== v4 回归结果 ===")
    for name, status, evidence in rows:
        print(f"[{status:4s}] {name:20s} {evidence}")
    fails = [r for r in rows if r[1] == "FAIL"]
    print(f"\n汇总：{len(rows) - len(fails)}/{len(rows)} PASS；R2 结论：{r2_verdict}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
