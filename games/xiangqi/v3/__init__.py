"""games/xiangqi/v3 —— v3 原语解释器（六大类 + 共享基座）。

由 games/xiangqi/engine.py 加载并消费 CompiledRules；不直接读取 game.json。
"""
from __future__ import annotations

from .vm import PrimitiveVM
from .context import Context
from .moves import MoveInterpreter
from .goal import GoalEvaluator
from .effects import EffectInterpreter

__all__ = [
    "PrimitiveVM", "Context", "MoveInterpreter",
    "GoalEvaluator", "EffectInterpreter",
]
