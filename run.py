#!/usr/bin/env python3
"""无限制棋局 v2.0 启动器。

代码根：
- 默认 ROOT = 本文件所在目录，行为与历史版本完全一致。
- 设置 CHESS_CODE_ROOT 后，进程级模块（main/core/agent）改为从该代码根加载，
  即使本 run.py 仍位于共享 root 也不会加载到共享代码（fail-fast 见下）。
"""
import os
import sys
from pathlib import Path

# 代码根：可由环境变量覆盖为房间自己的仓库构建目录。
_ROOT_ENV = os.environ.get("CHESS_CODE_ROOT")
ROOT = Path(_ROOT_ENV).resolve() if _ROOT_ENV else Path(__file__).resolve().parent

# fail-fast：托管模式下若代码根缺少入口，宁可拒绝启动，也不能静默回退到
# run.py 所在的共享 root（那会让三房又加载同一份 core，破坏隔离铁律）。
if _ROOT_ENV and not (ROOT / "main.py").is_file():
    raise SystemExit(
        "CHESS_CODE_ROOT=%s 缺少 main.py，拒绝回退到共享 root(%s)"
        % (ROOT, Path(__file__).resolve().parent)
    )

for p in (ROOT, ROOT / "core", ROOT / "agent"):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)

import uvicorn
from main import app

if __name__ == "__main__":
    port = int(os.environ.get("CHESS_PORT", "9401"))
    host = os.environ.get("CHESS_HOST", "0.0.0.0")
    uvicorn.run(app, host=host, port=port, log_level="info")
