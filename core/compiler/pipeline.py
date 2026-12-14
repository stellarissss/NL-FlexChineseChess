"""编译器入口：load_game / compile_game（冻结 API）。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from . import catalog as C
from .errors import CompilationResult
from .stages import (CompileContext, stage1_schema, stage2_primitives,
                     stage3_references, stage4_combinations, stage5_semantics)


def load_game(game_path) -> Dict[str, Any]:
    """读取单一 SSOT game.json。路径可以是 str / Path。"""
    p = Path(game_path)
    if not p.is_file():
        raise FileNotFoundError(f"game.json 不存在: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def _source_hash(game: Dict[str, Any]) -> str:
    """规范序列化的 hash：字段顺序变动不改变版本标识。"""
    payload = json.dumps(game, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compile_game(game: dict, game_id: str = "xiangqi") -> CompilationResult:
    """五阶段编译；任何阶段发现的错误一次性聚合返回。

    Args:
        game: game.json 解析后的 dict
        game_id: 仅用于结果标注，不参与语义

    Returns:
        CompilationResult；成功时 .compiled 为 CompiledRules dict。
    """
    ctx = CompileContext(game=game if isinstance(game, dict) else {})

    stage1_schema(ctx)
    if not ctx.norm:                       # 顶层根本不是对象，无法继续
        return CompilationResult(False, ctx.errors, ctx.warnings, None, game_id)

    stage2_primitives(ctx)
    stage3_references(ctx)
    stage4_combinations(ctx)
    stage5_semantics(ctx)

    if ctx.errors:
        return CompilationResult(False, ctx.errors, ctx.warnings, None, game_id)

    norm = ctx.norm
    compiled: Dict[str, Any] = {
        "schema": C.SCHEMA_VERSION,
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "source_hash": _source_hash(game),
        "sections": {
            "board": norm["board"],
            "moves": norm["moves"],
            "goal": norm["goal"],
            "turn": norm["turn"],
            "mechanisms": norm["mechanisms"],
            "effects": norm["effects"],
            "ai": norm["ai"],
        },
        "diagnostics": list(ctx.warnings),
    }
    return CompilationResult(True, [], ctx.warnings, compiled, game_id)


__all__ = ["compile_game", "load_game"]
