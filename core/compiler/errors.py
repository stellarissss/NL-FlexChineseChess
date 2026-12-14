"""v3 编译器错误结构与 CompilationResult（冻结 API 的一部分）。

错误结构严格对齐手册 14.1：{code, path, constraint, suggestion, example}。
每个错误必须携带 path + constraint + suggestion，Agent 可据此一轮修完。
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
    "E_CIRCULAR_EFFECT",
    "E_VAR_UNINITIALIZED",
    "E_PLUGIN_NOT_REGISTERED",
    "E_SEMANTIC_INVALID",
)


def make_error(code: str, path: str, constraint: str, suggestion: str,
               example: Any = None) -> Dict[str, Any]:
    """构造一条机器可读编译错误。"""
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
    """编译结果。平台成员依赖的公开字段：ok / errors / warnings / compiled / to_dict()。"""

    ok: bool
    errors: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[Dict[str, Any]] = field(default_factory=list)
    compiled: Optional[Dict[str, Any]] = None
    game_id: str = "xiangqi"

    def to_dict(self) -> Dict[str, Any]:
        """机器可读输出；同时提供 success 别名兼容手册 14.1 的示例。"""
        return {
            "ok": self.ok,
            "success": self.ok,
            "game_id": self.game_id,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "compiled": self.compiled,
        }

    def __bool__(self) -> bool:
        return self.ok


__all__ = ["CompilationResult", "make_error", "make_warning", "ERROR_CODES"]
