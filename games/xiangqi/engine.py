"""象棋引擎（v4.0 · 开放原语内核驱动）。

v4 起规则不再由本文件解释：本文件只是把 games/xiangqi/game.json 接到
core.lang 的通用引擎上（new_state / legal_actions / apply_action / goals /
effects / AI 全部由 game.json 的表达式数据决定，内核零棋种分支）。

  v4: game.json（defs 开放原语 + 规则表达式）
        → core.compiler.compile_game → CompiledRules
        → core.lang.engine.RulesEngine
        → 本文件（只给 id / 元信息 / game.json 路径）
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from core.compiler import compile_game, load_game
from core.lang.engine import RulesEngine


class Engine(RulesEngine):
    id = "xiangqi"
    name = "无限制象棋"
    interaction = "move"
    config_files: List[str] = []

    def __init__(self, configs: Dict[str, Any]):
        game_path = Path(__file__).resolve().parent / "game.json"
        game = load_game(game_path)
        super().__init__(configs or {}, game=game, game_id=self.id)
