"""全局路径与运行时布局。

v2.0 的关键设计：**代码（可被 Agent 改写）与运行时状态分离**。
- 代码位于 app 根目录，由 Agent 在 staging 构建目录中修改，验收后热发布。
- 对局状态位于 runtime/state/，不会因代码发布而丢失。

正规构筑（每房独立代码根）：
- CHESS_CODE_ROOT 可把「进程级代码根」指向房间自己的仓库构建目录；
  core/agent/main.py/run.py/tools 从该根加载，彻底隔绝共享 root。
- 未设置 CHESS_CODE_ROOT 时，CODE_ROOT 退化为 paths.py 所在包的父目录，
  与历史行为逐字节一致（核心版单用户 / 旧多实例不受影响）。
- games/static 始终走 active build（见 active_build_dir），与代码根解耦：
  代码根只提供基线默认态，玩法改动在 active build，两者不会互相覆盖。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

# 代码根：进程级模块（core/agent/main/run/tools）的唯一加载源。
# 由 run.py 注入 sys.path；这里作为「未发布 build 时的 games/static 默认态」与
# 「运行时默认目录」的基准。MANAGED 标志供运行时判断是否禁止回写代码根。
_CODE_ROOT_ENV = os.environ.get("CHESS_CODE_ROOT")
MANAGED_CODE_ROOT = bool(_CODE_ROOT_ENV)
CODE_ROOT = Path(_CODE_ROOT_ENV).resolve() if _CODE_ROOT_ENV else Path(__file__).resolve().parent.parent

# APP_ROOT 保留为兼容别名：历史代码（main.py、_apply_core_changes 等）都引用它，
# 指向代码根即可让所有旧引用自动对齐到 CHESS_CODE_ROOT，无需逐处修改。
APP_ROOT = CODE_ROOT
# 多实例支持：CHESS_RUNTIME_DIR 可指向独立运行时目录（构建/对局状态/日志互不干扰），
# 多个进程各有自己的代码根与状态目录，彻底隔离，例如 room1/room2/room3 三局并行。
RUNTIME_DIR = Path(os.environ.get("CHESS_RUNTIME_DIR") or (CODE_ROOT / "runtime"))
BUILDS_DIR = RUNTIME_DIR / "builds"
STATE_DIR = RUNTIME_DIR / "state"
LOG_DIR = RUNTIME_DIR / "logs"
ACTIVE_POINTER = RUNTIME_DIR / "active.json"

for _d in (RUNTIME_DIR, BUILDS_DIR, STATE_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def read_active() -> dict:
    """读取当前生效的构建指针。"""
    try:
        return json.loads(ACTIVE_POINTER.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_active(data: dict) -> None:
    tmp = ACTIVE_POINTER.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ACTIVE_POINTER)


def active_build_dir() -> Path:
    """返回当前生效构建的根目录；未发布过则为 app 根目录。"""
    info = read_active()
    bid = info.get("build")
    if bid:
        p = BUILDS_DIR / bid
        if p.is_dir():
            return p
    return APP_ROOT


def active_game_id() -> str:
    info = read_active()
    return info.get("game") or "xiangqi"
