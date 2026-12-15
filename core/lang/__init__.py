"""v4 内核（core.lang）：JSON 表达式 VM + 通用几何 + 通用规则引擎。

公开入口：
    compile_game / load_game / CompiledRules      （core.lang.compile）
    RulesEngine                                    （core.lang.engine）
    OPS / SPECIAL_FORMS / kernel_docs              （内核算子清单）
    Searcher                                       （core.lang.search，通用 AI）
"""
from .compile import CompiledRules, PieceDef, compile_game, load_game, SCHEMA_VERSION
from .errors import CompilationResult, ERROR_CODES, make_error, make_warning
from .geometry import Board, Region, View, sym_expand, SYMS
from .ops import OPS, SPECIAL_FORMS, kernel_docs
from .runtime import BudgetExceeded, Env, Fn, Journal, LangError, Runtime

__all__ = [
    "compile_game", "load_game", "CompiledRules", "PieceDef", "SCHEMA_VERSION",
    "CompilationResult", "ERROR_CODES", "make_error", "make_warning",
    "Board", "Region", "View", "sym_expand", "SYMS",
    "OPS", "SPECIAL_FORMS", "kernel_docs",
    "Env", "Fn", "Journal", "Runtime", "LangError", "BudgetExceeded",
]
