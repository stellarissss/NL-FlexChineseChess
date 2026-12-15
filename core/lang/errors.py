"""v4 编译器错误结构与 CompilationResult（公开契约）。

错误结构：{code, path, constraint, suggestion, example?} —— 每条错误必须带
path + constraint + suggestion，Agent 可据此一轮修完（延续 v3 错误契约）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

ERROR_CODES = (
    "E_SCHEMA_TYPE",
    "E_SCHEMA_REQUIRED",
    "E_SCHEMA_UNKNOWN_KEY",
    "E_PRIMITIVE_UNKNOWN",
    "E_REF_UNRESOLVED",
    "E_COMBINATION_INVALID",
    "E_CIRCULAR_DEF",
    "E_CIRCULAR_EFFECT",
    "E_VAR_UNINITIALIZED",
    "E_PLUGIN_NOT_REGISTERED",
    "E_SEMANTIC_INVALID",
)


def make_error(code: str, path: str, constraint: str, suggestion: str,
               example: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {
        "code": code,
        "path": path,
        "constraint": constraint,
        "suggestion": suggestion,
    }
    if example is not None:
        err["example"] = example
    return err


def make_warning(code: str, path: str, message: str) -> Dict[str, Any]:
    return {"code": code, "path": path, "message": message}


@dataclass
class CompilationResult:
    """编译结果。公开字段：ok / errors / warnings / compiled / to_dict()。"""

    ok: bool
    errors: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[Dict[str, Any]] = field(default_factory=list)
    compiled: Optional[Any] = None
    game_id: str = "xiangqi"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "success": self.ok,
            "game_id": self.game_id,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "compiled": None if self.compiled is None else (
                self.compiled if isinstance(self.compiled, dict)
                else getattr(self.compiled, "summary", lambda: self.compiled)()),
        }

    def __bool__(self) -> bool:
        return self.ok


__all__ = ["CompilationResult", "make_error", "make_warning", "ERROR_CODES"]
