"""构建工作区：Agent 在隔离副本里改代码，验收后原子发布。

设计要点
- **构建即产物**：runtime/builds/<id>/ 是完整可运行的应用副本；发布 = 切换
  runtime/active.json 指针，毫秒级生效，随时可回滚。
- **状态隔离**：每个构建自带 runtime/ 目录，校验时的对局不会污染玩家的棋局。
- **核心改动**：若 Agent 修改了 core/ main.py run.py agent/，发布后需要重启进程
  才能生效；games/ 与 static/ 则完全热更新。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core import paths

COPY_ITEMS = ["run.py", "main.py", "core", "agent", "games", "static", "tools"]
# 核心代码永远以 APP_ROOT 为唯一真源：构建里的 core 只是「可编辑副本」，
# 如果从上一个构建继承，就会把 app 根目录后来修好的补丁悄悄覆盖回去。
CORE_ITEMS = ["run.py", "main.py", "core", "agent", "tools"]
ASSET_ITEMS = ["games", "static"]
IGNORE = shutil.ignore_patterns(
    "runtime", "venv", "__pycache__", "*.pyc", ".git", "node_modules",
    "*.log", ".DS_Store", "_shots",
)
CORE_PREFIXES = ("core/", "agent/", "main.py", "run.py", "tools/")


def _hash_tree(root: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for base in COPY_ITEMS:
        p = root / base
        if not p.exists():
            continue
        if p.is_file():
            out[base] = hashlib.sha1(p.read_bytes()).hexdigest()
            continue
        for f in p.rglob("*"):
            if f.is_file() and "__pycache__" not in f.parts:
                rel = str(f.relative_to(root))
                try:
                    out[rel] = hashlib.sha1(f.read_bytes()).hexdigest()
                except Exception:
                    pass
    return out


class Build:
    def __init__(self, build_id: str, root: Path):
        self.id = build_id
        self.root = root

    # ── 路径守卫 ──
    # 只拦「写」：agent/ 是 Agent 自身运行时，从构建内改等于改裁判。
    # 读是诊断视图，允许查看——提示词第二节对平台代码的承诺本就是「可读不可写」。
    # 曾因读写一视同仁，读 agent/runtime.py 也报「禁止修改」，被 AI 当成可重试的
    # 普通错误，反复重试 13 次直到 80 步耗尽（P1-D 事故）。
    FORBIDDEN_PREFIXES = ("agent/",)

    def resolve(self, rel: str, *, for_write: bool = False) -> Path:
        """解析相对路径；仅 for_write=True 时施加平台代码写黑名单。

        读（read / list_dir / tools 的 read_file、grep）走默认，平台源码只读可见；
        写（write / delete）显式传 for_write=True，与 tools.guard_write 叠加防护，
        放宽读不构成写后门。
        """
        rel = (rel or "").lstrip("/")
        target = (self.root / rel).resolve()
        if not str(target).startswith(str(self.root.resolve())):
            raise ValueError(f"路径越界: {rel}")
        if any(part in ("..",) for part in Path(rel).parts):
            raise ValueError(f"非法路径: {rel}")
        if rel.startswith("runtime/") or "/venv/" in f"/{rel}":
            raise ValueError("该路径不可编辑")
        if for_write:
            for p in self.FORBIDDEN_PREFIXES:
                if rel == p.rstrip("/") or rel.startswith(p):
                    raise ValueError(
                        f"{p} 是 Agent 自身的运行时代码，禁止修改；"
                        f"若确需新工具能力，请在 summary 里说明，由人工评估")
        return target

    def read(self, rel: str) -> str:
        p = self.resolve(rel)
        if not p.exists() or not p.is_file():
            raise FileNotFoundError(rel)
        return p.read_text(encoding="utf-8", errors="replace")

    def write(self, rel: str, content: str):
        p = self.resolve(rel, for_write=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, p)

    def delete(self, rel: str):
        p = self.resolve(rel, for_write=True)
        if p.is_file():
            p.unlink()

    def list_dir(self, rel: str = "", depth: int = 2) -> List[str]:
        base = self.resolve(rel) if rel else self.root
        out: List[str] = []
        base_depth = len(base.parts)
        for p in sorted(base.rglob("*")):
            relp = p.relative_to(base)
            if any(x in relp.parts for x in ("__pycache__", "runtime", "venv", ".git")):
                continue
            if len(relp.parts) > depth:
                continue
            out.append(str(p.relative_to(self.root)) + ("/" if p.is_dir() else ""))
            if len(out) >= 400:
                break
        return out

    def changed_files(self) -> List[str]:
        base = _hash_tree(self.root)
        orig = self.base_hashes
        changed = []
        for k, v in base.items():
            if orig.get(k) != v:
                changed.append(k)
        for k in orig:
            if k not in base:
                changed.append(k + " (deleted)")
        return sorted(changed)

    def needs_restart(self) -> bool:
        """是否需要冷启动（进程级重启）。

        games/ 下的 .py 不再触发冷启动：core/engine.load_engine 已按构建目录
        隔离模块命名空间（裸名 import 的 rule_engine/ai 等在加载时弹出并恢复，
        不会串构建），发布时 session.reload(full=False) 即可干净热替换，
        并有发布后 _opening_sig 自检兜底。游戏改动热更新 = 页面秒级生效，
        不再有「服务重启窗口期打不开」的问题。

        仅 core/ main.py run.py agent/ tools/ 这类进程级核心代码才冷启动。
        """
        for f in self.changed_files():
            rel = f.split(" ")[0]
            if rel.startswith(CORE_PREFIXES):
                return True
        return False

    def touches_rules(self) -> bool:
        """走子规则/棋盘几何/棋子定义是否变了。

        2026-11-07 起**不再触发重开**：它只用于告诉发布编排「需要把新引擎
        引入的结构性 state 字段热并入当前对局」（见 core/state.hot_merge）。
        棋盘重开只允许「某方胜利 / 玩家手动」两条途径。

        v4 起 game.json 是对局规则的唯一真源（含 setup 摆子），改它同时算
        规则改动；摆子是否真变了由 touches_initial_layout() 单独判定。
        旧 v2/v3 的 configs/{board,rules,pieces_red,pieces_black}.json 与
        board_state.json 仍被兼容识别（历史构建里可能还在改这些文件）。
        """
        rule_files = {"board.json", "rules.json", "pieces_red.json",
                      "pieces_black.json", "engine.py", "game.json"}
        for f in self.changed_files():
            rel = f.split(" ")[0]
            if not rel.startswith("games/"):
                continue
            base = rel.rsplit("/", 1)[-1]
            if rel.endswith(".py") or base in rule_files:
                return True
        return False

    def touches_initial_layout(self) -> bool:
        """初始布局（摆子）是否变了 —— 可以并入当前对局，不必重开。

        v4：摆子写在 games/<id>/game.json 的 setup 里，必须与上一版（当前
        生效构建，其次出厂 APP_ROOT）逐字段对比 —— **不能**只看「改了
        game.json」：adopt 是「按新布局搬棋子」（作弊语义），布局没变却
        误调会把玩家走动的棋子瞬间拉回开局位。
        旧 v3 的 configs/initial/board_state.json 仍识别（文件级变化）。
        """
        for f in self.changed_files():
            rel = f.split(" ")[0]
            if not rel.startswith("games/"):
                continue
            base = rel.rsplit("/", 1)[-1]
            if base == "board_state.json":
                return True
            if base == "game.json" and self._game_setup_changed(rel):
                return True
        return False

    def _game_setup_changed(self, rel: str) -> bool:
        """v4 game.json 的 setup（摆子）与上一版是否不同；没有可比基线时按未变处理。"""
        root = getattr(self, "root", None)
        if root is None:
            return False
        try:
            new = json.loads((Path(root) / rel).read_text(encoding="utf-8"))
        except Exception:
            return False
        old = None
        for base in (Path(paths.active_build_dir()), Path(paths.APP_ROOT)):
            try:
                p = Path(base) / rel
                if p.is_file():
                    old = json.loads(p.read_text(encoding="utf-8"))
                    break
            except Exception:
                continue
        if not isinstance(old, dict) or not isinstance(new, dict):
            return False
        return _setup_signature(new) != _setup_signature(old)


def _setup_signature(game: dict) -> str:
    """v4 game.json 的「摆子签名」：setup（初始棋子）+ 棋盘尺寸。

    只取会影响「初始局面」的部分：defs/pieces/turn/goal/ai 改了不算摆子变动。
    """
    return json.dumps({"setup": game.get("setup") or {},
                       "size": (game.get("board") or {}).get("size")},
                      sort_keys=True, ensure_ascii=False, default=str)


def _new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"


def create_build(base_dir: Path) -> Build:
    """从当前生效的美术/棋种 + 应用根目录的核心代码，复制出一个可编辑构建。

    - games/ static/ 取自 base_dir（当前生效构建），Agent 才能接着上次的成果改；
    - core/ agent/ main.py run.py tools/ 恒取自 APP_ROOT，避免核心代码版本漂移。
    """
    bid = _new_id()
    root = paths.BUILDS_DIR / bid
    root.mkdir(parents=True, exist_ok=True)

    def _copy(src: Path, dst: Path):
        if not src.exists():
            return
        if src.is_dir():
            shutil.copytree(src, dst, ignore=IGNORE, dirs_exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    for item in ASSET_ITEMS:
        _copy(Path(base_dir) / item, root / item)
    for item in CORE_ITEMS:
        _copy(paths.APP_ROOT / item, root / item)

    (root / "runtime").mkdir(exist_ok=True)
    b = Build(bid, root)
    b.base_hashes = _hash_tree(root)
    return b


def baseline_build(info: Optional[Dict] = None) -> str:
    """返回「本部署基线」的 build id（回滚的下界）。

    语义：发布脚本（release_build.py）写 active.json 时把当次发布的 build
    记为 baseline；Agent 在房内每次改玩法 promote 出的 build 都叠在基线之上。
    /api/agent/undo（rollback_last）只允许在这条「基线之后」的栈上回退，
    绝不能把房间退到部署前的旧构建。

    向后兼容（旧 active.json 没有 baseline 字段）：按「当前 build 就是基线」
    处理 —— 安全默认：此时撤回被拒（没有可撤回的修改），直到 AI 真发布过一次
    新版本（promote 会把当时的 build 补记为 baseline）才允许逐级撤回。
    """
    if info is None:
        info = paths.read_active()
    if isinstance(info.get("baseline"), str):
        return info["baseline"]
    return info.get("build") or ""


def promote(build: Build, game_id: str, prev_build: str = "") -> Tuple[bool, str]:
    """把构建设为当前生效版本（AI 修改产物，压在部署基线之上）。"""
    info = paths.read_active()
    cur = info.get("build") or ""
    baseline = baseline_build(info)
    history = [h for h in (info.get("history") or []) if isinstance(h, dict)]
    prev = {"build": cur, "game": info.get("game") or "xiangqi",
            "ts": time.time(), "baseline": baseline}
    if not history or history[-1].get("build") != prev["build"] or history[-1].get("game") != prev["game"]:
        history.append(prev)
    history = history[-20:]
    paths.write_active({
        "build": build.id,
        "game": game_id,
        "ts": time.time(),
        "history": history,
        "baseline": baseline,
        "version": "2.0.0-beta",
    })
    return True, build.id


def revert_to_pristine() -> None:
    """把生效指针退回「从未发布过任何构建」的出厂态（APP_ROOT 原始代码/配置）。"""
    info = paths.read_active()
    paths.write_active({
        "build": "",
        "game": info.get("game") or "xiangqi",
        "ts": time.time(),
        "history": [],
        "baseline": "",
        "version": "2.0.0-beta",
    })


def rollback_last() -> Tuple[bool, str]:
    """撤回最近一次 AI 修改（回退到上一版）；只能回到「本部署基线之后」的 build。

    2026-12 线上事故（QA-LIVE-002）：旧实现无校验地 hist.pop()，且 active.json
    的 history 里压着部署前几天的旧构建 —— 没有新发布时点一次撤回，房间直接
    降级回旧版本。修法：
      · 当前 build 就是基线（或没有 build）→ 拒绝：「没有可撤回的修改」；
      · 弹出目标必须是基线或基线之后发布过的 build（基线之前的旧层一律不可达；
        release_build.py 部署时会清洗旧 history，这里是第二道保险）；
      · 目标 build 目录已不存在（被 gc）→ 拒绝，避免指针指向不存在的目录。
    """
    info = paths.read_active()
    cur = info.get("build") or ""
    baseline = baseline_build(info)
    if not cur or cur == baseline:
        return False, "没有可撤回的修改（当前已是本部署的基线版本）"
    hist = [h for h in (info.get("history") or []) if isinstance(h, dict)]
    if not hist:
        return False, "没有可撤回的修改"
    last = hist.pop()
    target = last.get("build") or ""
    # 第二道保险：目标必须是基线本身或「基线之后」的构建。
    # 基线为空串表示出厂 APP_ROOT（允许）；否则目标 build 必须在磁盘上。
    if target:
        if not (paths.BUILDS_DIR / target).is_dir():
            return False, f"无法撤回：目标版本 {target} 已不存在"
        if baseline and target != baseline and last.get("baseline") != baseline:
            # 旧 active.json 遗留的、基线之前的层（没打 baseline 标记）不可达
            return False, "没有可撤回的修改（不会回退到本部署基线之前的旧版本）"
    paths.write_active({
        "build": target,
        "game": last.get("game") or "xiangqi",
        "ts": time.time(),
        "history": hist,
        "baseline": baseline,
        "version": "2.0.0-beta",
    })
    return True, f"已回滚到 {target or '初始版本'}"


def gc(keep: int = 12):
    """清理旧构建：保留最近 keep 个 + 永远保护 active / baseline / history 引用的 build。

    ENG-P0-028（QA-LIVE-008 B3 事故）：旧实现只跳过 active → promote() 后新 build 顶上来，
    把部署基线（release_build.py 写的 rel-… baseline）挤出「最近 keep 个」并被 rmtree；
    随后 rollback_last() 的保险（目标目录必须存在）就永远回不到基线（chess1 停在黑白棋
    交付 build，baseline 指向不存在的 rel-）。现在：
      保护集合 = active.build ∪ baseline_build(info) ∪ history[*].build
      —— 这几层「部署基线 / 回滚链」永不被 gc；
      —— 其余按 mtime 从新到旧保留，使总数补足到 keep 个（保护数量多于 keep 时全留）。
    promote / rollback_last 的语义不变（它们都保留 baseline 字段、history 里每项都带
    baseline 标记），所以这里读的是同一份「引用关系」。
    """
    try:
        info = paths.read_active()
        protected = set()
        active = info.get("build") or ""
        if active:
            protected.add(str(active))
        base = baseline_build(info)
        if base:
            protected.add(str(base))
        for h in (info.get("history") or []):
            if isinstance(h, dict) and h.get("build"):
                protected.add(str(h["build"]))
        dirs = sorted([d for d in paths.BUILDS_DIR.iterdir() if d.is_dir()],
                      key=lambda d: d.stat().st_mtime, reverse=True)
        protected &= {d.name for d in dirs}
        kept = len(protected)
        for d in dirs:
            if d.name in protected:
                continue
            if kept < keep:
                kept += 1
                continue
            shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass
