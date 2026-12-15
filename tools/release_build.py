#!/usr/bin/env python3
"""正规构筑发布脚本 —— 每房一份独立仓库构建，手动/按需触发。

设计定位（与工作室架构决策一致）
------------------------------------------------------------------
线上三房已从「共享 root 代码 + 覆盖同步」改为「每房一份独立代码根 +
发布脚本」。两层代码来源必须分清：

  1. 基线代码（baseline）：run.py / main.py / core / agent / tools。
     唯一真源是**仓库 HEAD**，不可变，Agent 在房内无权改写
     （agent/tools.py 的 WRITE_DENIED_PREFIXES 已禁止）。
     进程级 Python 模块从「房间代码根」(--code-root) 加载。

  2. 运行时资产（assets）：games / static。
     默认来自仓库（默认态）；若带 --preserve-runtime-assets，则保留该房间
     当前 active build 里的 games/static —— 这是 Agent 在房内的玩法改动，
     必须原样保留，绝不跨房复制。

发布动作
------------------------------------------------------------------
  * 从仓库 HEAD 导出基线代码（git archive；非 git 目录时回退工作区并告警）。
  * 生成新 build 到 <runtime-dir>/builds/<newid>/：
      - CORE_ITEMS 来自仓库 HEAD；
      - games/static 来自仓库默认态或旧 active build（保留开关）。
  * 原子写 <runtime-dir>/active.json 指向新 build，写入 baseline 基线标记，
    并清洗旧 history（部署前遗留的回滚层不可再被 /api/agent/undo 弹到）。
  * 若给出 --code-root，把基线代码原子同步到房间代码根，供进程冷启动加载。
  * 输出 md5 对账报告：基线代码必须逐文件 == 仓库 HEAD。

安全边界
------------------------------------------------------------------
  * 只写 builds/ / active.json / 代码根；绝不触碰 state/ claims/ secret/ 令牌。
  * 换 build 不丢对局状态（状态一直在 RUNTIME_DIR/state/）。
  * 全程无网络、无凭据、无 git push；--dry-run / --verify-only 只读。

用法示例
------------------------------------------------------------------
  # 本地模拟一房发布（保留运行时玩法改动）
  python tools/release_build.py --repo . --runtime-dir /tmp/rt1 \
      --code-root /tmp/rt1/code --room 1 --preserve-runtime-assets

  # 只校验某 build 的基线代码是否 == 仓库，不写任何文件
  python tools/release_build.py --repo . --runtime-dir /tmp/rt1 --verify-only

  # 预演，不落盘
  python tools/release_build.py --repo . --runtime-dir /tmp/rt1 --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# 必须与 agent/workspace.py 的 CORE_ITEMS / ASSET_ITEMS / IGNORE 保持一致。
CORE_ITEMS = ["run.py", "main.py", "core", "agent", "tools"]
ASSET_ITEMS = ["games", "static"]
IGNORE = shutil.ignore_patterns(
    "runtime", "venv", "__pycache__", "*.pyc", ".git", "node_modules",
    "*.log", ".DS_Store", "_shots",
)


# ── 基础工具 ──────────────────────────────────────────────────────

def _md5_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def md5_tree(root: Path, items: List[str]) -> Dict[str, str]:
    """计算给定条目集合的 {相对路径: md5}，忽略 pycache/日志/运行时目录。"""
    out: Dict[str, str] = {}
    for item in items:
        p = root / item
        if not p.exists():
            continue
        if p.is_file():
            out[item] = _md5_file(p)
            continue
        for f in p.rglob("*"):
            if not f.is_file():
                continue
            if "__pycache__" in f.parts or f.suffix == ".pyc":
                continue
            rel = str(f.relative_to(root))
            try:
                out[rel] = _md5_file(f)
            except OSError:
                pass
    return out


def _new_build_id() -> str:
    return "rel-" + time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"


def _copy(src: Path, dst: Path) -> None:
    if not src.exists():
        return
    if src.is_dir():
        shutil.copytree(src, dst, ignore=IGNORE, dirs_exist_ok=True)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _atomic_replace(src: Path, dst: Path) -> None:
    """把 src 原子落到 dst（文件 os.replace；目录两阶段 rename）。"""
    if dst.is_file() or (dst.exists() and not dst.is_dir()):
        os.replace(src, dst)
        return
    bak = dst.parent / (".%s.bak-%d" % (dst.name, os.getpid()))
    if dst.exists():
        if bak.exists():
            shutil.rmtree(bak, ignore_errors=True)
        os.rename(dst, bak)
    try:
        os.rename(src, dst)
    except Exception:
        if bak.exists() and not dst.exists():
            os.rename(bak, dst)
        raise
    if bak.exists():
        shutil.rmtree(bak, ignore_errors=True)


def _atomic_copy_into(src_root: Path, dst_root: Path, items: List[str]) -> None:
    """逐条目把 src_root/<item> 原子同步到 dst_root/<item>。"""
    dst_root.mkdir(parents=True, exist_ok=True)
    for item in items:
        src = src_root / item
        if not src.exists():
            continue
        stage = dst_root / (".%s.new-%d" % (item.replace("/", "_"), os.getpid()))
        if stage.exists():
            if stage.is_dir():
                shutil.rmtree(stage, ignore_errors=True)
            else:
                stage.unlink()
        _copy(src, stage)
        _atomic_replace(stage, dst_root / item)


# ── 仓库 HEAD 导出 ────────────────────────────────────────────────

def export_head(repo: Path, workdir: Path) -> Tuple[Path, str, Optional[str]]:
    """返回 (基线源目录, 来源方式, HEAD sha)。

    优先 git archive HEAD（纯 HEAD，不受工作区脏改动影响）；
    非 git 仓库 / git 不可用时回退工作区拷贝并告警。
    """
    head_sha: Optional[str] = None
    try:
        sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        if sha.returncode == 0:
            head_sha = sha.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass

    if head_sha:
        out = workdir / "head"
        out.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), "archive", "--format=tar", "HEAD"],
                capture_output=True, timeout=30,
            )
            if proc.returncode == 0:
                with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
                    tf.extractall(out)
                return out, "git archive HEAD", head_sha[:12]
        except (OSError, tarfile.TarError, subprocess.SubprocessError):
            pass

    # 回退：直接拿工作区（要求调用方自行保证干净；此处给出告警）。
    out = workdir / "worktree"
    out.mkdir(parents=True, exist_ok=True)
    for item in CORE_ITEMS + ASSET_ITEMS:
        _copy(repo / item, out / item)
    return out, "工作区拷贝（未取到 git HEAD，请确认仓库干净）", head_sha[:12] if head_sha else None


# ── active.json（与 core/paths.write_active 同语义）─────────────────

def read_active(runtime_dir: Path) -> dict:
    try:
        return json.loads((runtime_dir / "active.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_active(runtime_dir: Path, data: dict) -> None:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    ptr = runtime_dir / "active.json"
    tmp = ptr.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ptr)


# ── 对账报告 ──────────────────────────────────────────────────────

def compare_md5(base: Dict[str, str], target: Dict[str, str]) -> Tuple[List[str], List[str], List[str]]:
    """返回 (缺失, 不一致, 多余) 三份相对路径列表。"""
    missing = sorted(set(base) - set(target))
    extra = sorted(set(target) - set(base))
    diff = sorted(k for k in (set(base) & set(target)) if base[k] != target[k])
    return missing, diff, extra


def render_report(title: str, base: Dict[str, str], target: Dict[str, str],
                  base_label: str, target_label: str) -> bool:
    missing, diff, extra = compare_md5(base, target)
    ok = not missing and not diff and not extra
    print("┌─ %s" % title)
    print("│ 基线(%s): %d 文件  目标(%s): %d 文件" %
          (base_label, len(base), target_label, len(target)))
    if ok:
        print("│ ✔ 基线代码 md5 全部一致（%d/%d）" % (len(base), len(base)))
    else:
        for path in missing:
            print("│ ✘ 缺失      %s" % path)
        for path in diff:
            print("│ ✘ 不一致    %s  base=%s target=%s" %
                  (path, base.get(path, "-"), target.get(path, "-")))
        for path in extra:
            print("│ ! 目标多余  %s" % path)
    print("└─ %s" % ("PASS" if ok else "FAIL"))
    return ok


# ── 发布主流程 ────────────────────────────────────────────────────

def do_release(args: argparse.Namespace) -> int:
    repo = args.repo.resolve()
    runtime_dir = args.runtime_dir.resolve()
    if not repo.is_dir():
        print("错误：仓库源目录不存在：%s" % repo, file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="release-head-") as td:
        workdir = Path(td)
        src, how, sha = export_head(repo, workdir)
        print("[基线] 来源=%s  repo=%s  HEAD=%s" % (how, repo, sha or "-"))

        base_md5 = md5_tree(src, CORE_ITEMS)
        if not base_md5:
            print("错误：仓库未取到任何基线代码（core/agent/main/run/tools）", file=sys.stderr)
            return 2

        active = read_active(runtime_dir)
        prev_build = active.get("build") or ""
        prev_dir = runtime_dir / "builds" / prev_build if prev_build else None

        # 资产来源：默认仓库；保留开关下取旧 active build 的 games/static。
        asset_src = src
        asset_note = "仓库默认态"
        if args.preserve_runtime_assets:
            if prev_dir and prev_dir.is_dir():
                asset_src = prev_dir
                asset_note = "保留旧 build(%s) 的运行时 games/static" % prev_build
            else:
                asset_note = "保留开关已给，但无旧 build，回退仓库默认态"

        new_id = _new_build_id()
        build_dir = runtime_dir / "builds" / new_id

        print("[发布] room=%s  new_build=%s  资产=%s" %
              (args.room or "-", new_id, asset_note))
        print("[对账] 基线代码 %d 文件，md5 对账见下：" % len(base_md5))

        if args.dry_run:
            step = 0
            def say(msg):
                nonlocal step
                step += 1
                print("  %d) %s" % (step, msg))
            print("--- DRY RUN：以下动作不会落盘 ---")
            say("mkdir  %s" % build_dir)
            say("copy   %s -> %s  (%d 文件)" % (src, build_dir, len(base_md5)))
            say("copy   %s/{games,static} -> %s/" % (asset_src, build_dir))
            say("write  %s/active.json (build=%s, baseline=%s, history 清洗为 0 层)"
                % (runtime_dir, new_id, new_id))
            if args.code_root:
                say("sync   %s -> %s (基线代码)" % (build_dir, args.code_root.resolve()))
            say("state/ claims/ secret/ 令牌：不动")
            render_report("DRY RUN 基线对账（仓库 vs 仓库，预演）",
                          base_md5, md5_tree(src, CORE_ITEMS), "HEAD", "HEAD")
            return 0

        # 1) 生成新 build（临时目录 → 原子上架）。
        build_dir.parent.mkdir(parents=True, exist_ok=True)
        stage = build_dir.parent / (".%s.stage-%d" % (new_id, os.getpid()))
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True)
        for item in CORE_ITEMS:
            _copy(src / item, stage / item)
        for item in ASSET_ITEMS:
            _copy(asset_src / item, stage / item)
        (stage / "runtime").mkdir(exist_ok=True)

        # 2) 发布前对账：build 的基线代码必须 == 仓库 HEAD。
        built_md5 = md5_tree(stage, CORE_ITEMS)
        passed = render_report("发布前对账", base_md5, built_md5, "仓库HEAD", "新build")
        if not passed:
            print("发布中止：基线代码与仓库不一致。", file=sys.stderr)
            shutil.rmtree(stage, ignore_errors=True)
            return 1

        os.rename(stage, build_dir)

        # 3) 原子写 active.json：写入本次部署基线标记，并清洗旧 history。
        #
        # 为什么清洗 history：/api/agent/undo（workspace.rollback_last）只允许
        # 回到「本部署基线之后由 AI 修改产生的 build」。部署前遗留在 history 里的
        # 旧构建一旦被弹到，房间会降级回几天前的版本（QA-LIVE-002 事故实案）。
        # 因此部署 = 重置回滚栈：baseline=本次 build，history 清空（本部署内
        # 没有可撤回的 AI 修改）；之后 Agent 每次发布都由 promote() 在基线之上叠层。
        history: List[dict] = []
        old_history_n = len(active.get("history") or [])
        write_active(runtime_dir, {
            "build": new_id,
            "game": args.game_id,
            "ts": time.time(),
            "history": history,
            "baseline": new_id,
            "version": "2.0.0-beta",
            "released_by": "release_build.py",
        })
        print("[指针] active.json -> build=%s game=%s baseline=%s history=0（已清洗 %d 层旧历史）" %
              (new_id, args.game_id, new_id, old_history_n))

        # 4) 同步基线代码到房间代码根（供进程冷启动加载进程级模块）。
        code_root_ok = True
        if args.code_root:
            cr = args.code_root.resolve()
            _atomic_copy_into(build_dir, cr, CORE_ITEMS)
            # 代码根也放一份 games/static 默认态，作为无 active build 时的 fallback。
            _atomic_copy_into(src, cr, ASSET_ITEMS)
            cr_md5 = md5_tree(cr, CORE_ITEMS)
            code_root_ok = render_report("代码根对账", base_md5, cr_md5, "仓库HEAD", str(cr))
            print("[代码根] 已同步 %s（进程冷启动从此处加载 core/agent/main/run/tools）" % cr)

        # 5) 发布后复核。
        final_md5 = md5_tree(build_dir, CORE_ITEMS)
        final_ok = render_report("发布后复核", base_md5, final_md5, "仓库HEAD", build_dir.name)

        print("[完成] build=%s  基线对账=%s  代码根对账=%s" %
              (new_id, "PASS" if final_ok else "FAIL",
               "PASS" if code_root_ok else "FAIL"))
        print("[提示] 仅 games/static 变更无需重启；core/agent/main/run 变更需重启房间进程后生效。")
        print("[提示] 回滚：把 active.json 的 build 改回 history 中旧 id 即可（本页面热更新）。")
        return 0 if (final_ok and code_root_ok) else 1


def do_verify(args: argparse.Namespace) -> int:
    repo = args.repo.resolve()
    runtime_dir = args.runtime_dir.resolve() if args.runtime_dir else None
    if not repo.is_dir():
        print("错误：仓库源目录不存在：%s" % repo, file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="verify-head-") as td:
        src, how, sha = export_head(repo, Path(td))
        base_md5 = md5_tree(src, CORE_ITEMS)
        print("[基线] 来源=%s  HEAD=%s  基线文件=%d" % (how, sha or "-", len(base_md5)))

        targets: List[Tuple[str, Path]] = []
        if args.build:
            p = Path(args.build).resolve()
            targets.append((str(p), p))
        elif args.code_root:
            p = args.code_root.resolve()
            targets.append((str(p), p))
        elif runtime_dir:
            active = read_active(runtime_dir)
            bid = active.get("build") or ""
            p = runtime_dir / "builds" / bid if bid else runtime_dir
            targets.append(("active build(%s)" % (bid or "APP_ROOT"), p))
        else:
            print("错误：--verify-only 需给 --runtime-dir 或 --build 或 --code-root 之一", file=sys.stderr)
            return 2

        all_ok = True
        for label, p in targets:
            if not p.is_dir():
                print("错误：目标不存在：%s" % p, file=sys.stderr)
                all_ok = False
                continue
            all_ok = render_report("校验对账", base_md5, md5_tree(p, CORE_ITEMS),
                                   "仓库HEAD", label) and all_ok
        return 0 if all_ok else 1


# ── CLI ───────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="每房独立仓库构建发布脚本（基线代码来自 HEAD，运行时玩法改动可保留）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--repo", required=True, type=Path, help="仓库源目录（基线代码真源）")
    ap.add_argument("--runtime-dir", type=Path, help="目标 RUNTIME_DIR（builds/ 与 active.json 所在）")
    ap.add_argument("--code-root", type=Path, help="房间代码根：基线代码同步到此，进程冷启动加载")
    ap.add_argument("--room", help="房间编号/标识，仅用于报告，例如 1/2/3")
    ap.add_argument("--game-id", default="xiangqi", help="写入 active.json 的 game（默认 xiangqi）")
    ap.add_argument("--preserve-runtime-assets", action="store_true",
                    help="保留当前 active build 的 games/static（Agent 房内玩法改动）")
    ap.add_argument("--dry-run", action="store_true", help="只预演不落盘")
    ap.add_argument("--verify-only", action="store_true", help="只校验 md5，不发布")
    ap.add_argument("--build", type=Path, help="--verify-only 时指定要校验的 build 目录")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.verify_only:
        return do_verify(args)
    if not args.runtime_dir:
        print("错误：发布模式必须给 --runtime-dir", file=sys.stderr)
        return 2
    return do_release(args)


if __name__ == "__main__":
    sys.exit(main())
