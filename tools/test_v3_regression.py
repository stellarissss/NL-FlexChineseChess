#!/usr/bin/env python3
"""v3 回归套件 + R2 基线复核（HEAD c97d376）。

跑：python tools/test_v3_regression.py
只读工作区；HEAD 基线用 git archive 解到临时目录，不 stash / 不 checkout /
不 commit / 不改生产 configs。

覆盖：
  · tools/selftest.py
  · cache_pool/tests/
  · tools/test_piece_defs.py
  · tools/regress_freedom.py
  · tools/test_adopt_layout.py（当前树）与 HEAD(c97d376) 基线对照 → R2
  · migrate_v2_to_v3.py --verify / --output 写保护
"""
from __future__ import annotations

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
KNOWN_ADOPT_FAILURE = "既有棋子位置一个没动"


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

    # 5. 当前树 adopt_layout
    cur_rt = tmp / "rt-current"
    cur_rt.mkdir(parents=True, exist_ok=True)
    rc, cur_out, cur_err = run([sys.executable, "tools/test_adopt_layout.py"], ROOT,
                               env={"CHESS_RUNTIME_DIR": str(cur_rt)}, timeout=420)
    cur_fails = adopt_failures(cur_out)
    expected_current = (cur_fails == [KNOWN_ADOPT_FAILURE])
    parse_bool(rows, "adopt_layout(当前)", expected_current,
               f"rc={rc} 失败项={cur_fails}；预期仅已知失败项『{KNOWN_ADOPT_FAILURE}』")

    # 6. R2：HEAD(c97d376) 基线复现（git archive → 临时目录）
    head_root = tmp / "head-baseline"
    head_root.mkdir(parents=True, exist_ok=True)
    arch = subprocess.run(["git", "-C", str(ROOT), "archive", BASE_REF],
                          capture_output=True)
    untar = subprocess.run(["tar", "-x", "-C", str(head_root)], input=arch.stdout,
                           capture_output=True)
    if arch.returncode != 0 or untar.returncode != 0:
        head_ok = False
        head_fails, head_pos = [], "git archive 失败"
    else:
        head_rt = head_root / "rt"
        head_rt.mkdir(parents=True, exist_ok=True)
        rc_h, head_out, head_err = run(
            [sys.executable, str(head_root / "tools/test_adopt_layout.py")],
            head_root,
            env={"CHESS_CODE_ROOT": str(head_root), "CHESS_RUNTIME_DIR": str(head_rt)},
            timeout=420)
        head_fails = adopt_failures(head_out)
        m = re.search(r"adopt: (\{.*?\})", head_out)
        head_pos = m.group(1) if m else head_out.strip()[:160]
        head_ok = head_fails == [KNOWN_ADOPT_FAILURE]
        rows.append(("R2-HEAD基线", "PASS" if head_ok else "FAIL",
                     f"ref={BASE_REF} rc={rc_h} 失败项={head_fails}；{head_pos}"))
    r2_verdict = ("既有问题（HEAD 基线同项失败，非 v3 引入）"
                  if head_ok and expected_current else "无法证明为既有问题")
    rows.append(("R2-归因", "PASS" if head_ok and expected_current else "FAIL",
                 f"当前={cur_fails}；HEAD={head_fails}；结论={r2_verdict}"))

    # 7. 迁移脚本 --verify + 写保护
    rc, out, err = run([sys.executable, "tools/migrate_v2_to_v3.py", "--verify"], ROOT)
    verify_ok = rc == 0 and '"ok": true' in out
    parse_bool(rows, "migrate --verify", verify_ok,
               f"rc={rc} {out.strip().splitlines()[0][:120] if out.strip() else err[-120:]}")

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
    print("=== v3 回归结果 ===")
    for name, status, evidence in rows:
        print(f"[{status:4s}] {name:20s} {evidence}")
    fails = [r for r in rows if r[1] == "FAIL"]
    print(f"\n汇总：{len(rows) - len(fails)}/{len(rows)} PASS；R2 结论：{r2_verdict}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
