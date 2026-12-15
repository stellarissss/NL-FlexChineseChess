"""规则编译器门面（公开 API 冻结：compile_game / load_game / CompilationResult）。

v4 的内核实现在 core.lang.compile；本模块只做兼容转发，保证旧调用点
（agent/validate.py、agent/tools.py、测试里的 unittest.mock.patch("core.compiler.compile_game")）
继续按既有契约工作。
"""
from __future__ import annotations

from core.lang import errors as _errors
from core.lang import ops as _ops
from core.lang.compile import (CompiledRules, PieceDef, SCHEMA_VERSION,  # noqa: F401
                               compile_game, load_game)
from core.lang.errors import (CompilationResult, ERROR_CODES, make_error,  # noqa: F401
                              make_warning)

# 兼容：旧代码按 domain 取原语名；v4 只有一层「内核 op + 特殊形式」。
_DOMAINS = ("kernel", "move", "goal", "turn", "mech", "effect", "condition", "selector")


def primitive_names(domain: str = "") -> list:
    return sorted(set(_ops.OPS) | set(_ops.SPECIAL_FORMS))


def list_primitives() -> dict:
    return {"kernel": _ops.kernel_docs()}


__all__ = [
    "compile_game", "load_game", "CompilationResult", "CompiledRules", "PieceDef",
    "ERROR_CODES", "make_error", "make_warning", "primitive_names", "list_primitives",
    "SCHEMA_VERSION",
]
