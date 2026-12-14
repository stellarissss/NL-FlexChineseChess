"""v3 规则编译器（冻结内核 · Agent 只读）。

公开 API（签名冻结，平台成员依赖）：
    compile_game(game: dict, game_id: str = "xiangqi") -> CompilationResult
    load_game(game_path) -> dict

CompilationResult:
    .ok: bool
    .errors: list[dict]        # {code, path, constraint, suggestion, example?}
    .warnings: list
    .compiled: dict | None     # CompiledRules
    .to_dict() -> dict

CompiledRules:
    {schema, compiled_at, source_hash,
     sections: {board, moves, goal, turn, mechanisms, effects, ai},
     diagnostics}
"""
from __future__ import annotations

from .catalog import primitive_names
from .errors import CompilationResult, ERROR_CODES, make_error, make_warning
from .pipeline import compile_game, load_game

__all__ = [
    "compile_game",
    "load_game",
    "CompilationResult",
    "ERROR_CODES",
    "make_error",
    "make_warning",
    "primitive_names",
]
