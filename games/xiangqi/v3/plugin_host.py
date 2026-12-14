"""v3 插件宿主（PluginHost）：手册 §16.3 插件契约 + §16.4 五条强约束落地。

纯标准库实现（AST 静态扫描 + 受限 builtins + 超时熔断），不新增依赖：
环境未安装 RestrictedPython（已核实 pip3 show 返回 not found），故不引入第三方包，
避免部署环境缺包导致插件通道整体不可用。

强约束对应
----------
1. 沙箱执行：_scan_ast() 静态拒绝危险 import / 双下划线属性 / exec/eval/open 等；
   _SAFE_BUILTINS 只暴露确定性纯函数；插件代码在隔离 globals 中 exec。
2. 注册门禁：只加载 registry.json 中登记且 PLUGIN_META.id 与注册 id 一致的插件；
   provides 必须在白名单内。game.json 顶层 plugins_registry 由编译器负责校验。
3. 只增不改：插件源文件只读加载（read_text），宿主从不写回；内核零改动。
4. 编译期校验：宿主侧按 PLUGIN_META.params_schema 做必填/类型校验（调用点），
   编译器侧 stages.py 对 custom+plugin 引用做最小结构校验（见 stages.py）。
5. 确定性：受限 builtins 不含 random/time/datetime；import 白名单仅 math；
   随机只能通过宿主注入的 state_rng(key)（由 state 内容定种子）取得。

超时熔断
--------
* 主线程：signal.setitimer(ITIMER_REAL) + SIGALRM 处理器抛受控 PluginTimeout，
  可打断纯 Python 死循环；退出时恢复原处理器与原定时器。
* 非主线程：signal 不可用（CPython 限制），改用 sys.settrace 逐行检查 deadline，
  对纯 Python 死循环同样有效；无法打断长时间 C 调用——但插件拿不到可发起
  长 C 调用的内置函数（无 open/socket/ subprocess/re），故边界可控。
* 两条路径都把受控异常转成 PluginExecutionError(kind="timeout")；调用方
  PrimitiveVM.eval_plugin 记录为运行错误并返回 False，引擎不被拖死。
"""
from __future__ import annotations

import ast
import json
import math
import os
import re
import signal
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# ── 与实际插件调用契约对齐（agent/tools.py 的 ALLOWED_PLUGIN_PROVIDES）──
ALLOWED_PROVIDES = frozenset({
    "goal.pattern", "move", "mech", "effect", "region.condition",
    "condition", "selector", "region", "action",
})
_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_PLUGIN_FILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.py$")

# import 白名单：只允许确定性数学工具，且以受限代理对象注入（不含 __ 属性面）。
_SAFE_MODULE_NAMES = frozenset({"math"})
_MATH_PROXY = types.SimpleNamespace(**{
    k: getattr(math, k) for k in (
        "sqrt", "floor", "ceil", "fabs", "hypot", "isfinite", "isinf", "isnan",
        "log", "log2", "log10", "exp", "sin", "cos", "tan", "gcd", "pi", "e",
        "inf", "nan",
    ) if hasattr(math, k)
})
_SAFE_MODULES: Dict[str, Any] = {"math": _MATH_PROXY}

# 被静态拒绝的全局名（出现即拒绝，无论是否调用）。
_FORBIDDEN_NAMES = frozenset({
    "open", "exec", "eval", "compile", "__import__", "input", "breakpoint",
    "globals", "locals", "vars", "getattr", "setattr", "delattr", "hasattr",
    "dir", "help", "memoryview", "object", "type", "super", "print",
    "classmethod", "staticmethod", "property",
})

# 受限 builtins：确定性 + 无 I/O + 无反射。刻意不提供 random / time / datetime。
_SAFE_BUILTINS: Dict[str, Any] = {
    "bool": bool, "int": int, "float": float, "str": str,
    "len": len, "list": list, "dict": dict, "set": set, "tuple": tuple,
    "range": range, "min": min, "max": max, "sum": sum, "abs": abs,
    "sorted": sorted, "reversed": reversed, "enumerate": enumerate, "zip": zip,
    "any": any, "all": all, "isinstance": isinstance, "round": round,
    "pow": pow, "divmod": divmod, "chr": chr, "ord": ord,
    "Exception": Exception, "ValueError": ValueError, "TypeError": TypeError,
    "KeyError": KeyError, "IndexError": IndexError, "StopIteration": StopIteration,
}


# ── 受控异常 ──────────────────────────────────────────────────────────
class PluginSecurityError(Exception):
    """插件未通过静态门禁（import / 双下划线 / 危险内置 / 契约不符）。"""


class PluginTimeout(Exception):
    """超时熔断的内部信号；对外统一包装成 PluginExecutionError。"""


class PluginExecutionError(Exception):
    """插件加载/运行的受控错误。kind ∈ security|timeout|schema|runtime|contract。"""

    def __init__(self, plugin_id: str, kind: str, detail: str):
        self.plugin_id = plugin_id
        self.kind = kind
        self.detail = detail
        super().__init__(f"[plugin:{plugin_id}] {kind}: {detail}")

    def as_dict(self) -> Dict[str, str]:
        return {"plugin": self.plugin_id, "kind": self.kind, "detail": self.detail}


# ── AST 静态扫描 ──────────────────────────────────────────────────────
def _dunder(name: Optional[str]) -> bool:
    return bool(name) and name.startswith("__")


def _scan_ast(tree: ast.Module, plugin_id: str) -> Tuple[Optional[ast.FunctionDef], dict, set]:
    """返回 (evaluate 函数节点, PLUGIN_META 字面量 dict, 允许的 import 模块名集合)。

    任一条违反手册 §16.4 的沙箱约束即抛 PluginSecurityError。
    """
    meta: Optional[dict] = None
    evaluate: Optional[ast.FunctionDef] = None
    imports: set = set()

    # 顶层先取 PLUGIN_META / evaluate，避免被嵌套同名节点误导。
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "PLUGIN_META":
                    try:
                        meta = ast.literal_eval(node.value)
                    except Exception as exc:
                        raise PluginSecurityError(
                            f"PLUGIN_META 必须是字面量（literal_eval 失败）: {exc}")
        elif isinstance(node, ast.FunctionDef) and node.name == "evaluate":
            evaluate = node

    if meta is None:
        raise PluginSecurityError("缺少 PLUGIN_META 字面量定义")
    if not isinstance(meta, dict):
        raise PluginSecurityError("PLUGIN_META 必须是 dict")
    if evaluate is None:
        raise PluginSecurityError("缺少 evaluate(params, state, ctx) 函数")
    if len(evaluate.args.args) < 3:
        raise PluginSecurityError("evaluate 必须接受 (params, state, ctx) 三个位置参数")
    if evaluate.decorator_list:
        raise PluginSecurityError("evaluate 不允许装饰器（防止运行时改写）")

    # 递归扫描所有节点。
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""])
            for name in names:
                root = name.split(".")[0]
                if root not in _SAFE_MODULE_NAMES:
                    raise PluginSecurityError(f"禁止 import 非白名单模块: {name}")
                imports.add(root)
            continue
        if isinstance(node, ast.Attribute) and _dunder(node.attr):
            raise PluginSecurityError(f"禁止双下划线属性访问: .{node.attr}")
        if isinstance(node, ast.Name):
            if _dunder(node.id) or node.id in _FORBIDDEN_NAMES:
                raise PluginSecurityError(f"禁止引用内置/双下划线名: {node.id}")
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # 拦截 getattr(obj, "__globals__") 之类的字符串绕过。
            v = node.value
            if v.startswith("__") and v.endswith("__"):
                raise PluginSecurityError(f"禁止双下划线字符串常量: {v}")
            continue
        if isinstance(node, ast.keyword) and _dunder(node.arg):
            raise PluginSecurityError(f"禁止双下划线关键字参数: {node.arg}")
        if isinstance(node, ast.FunctionDef) and (_dunder(node.name) or node.decorator_list):
            raise PluginSecurityError(f"禁止双下划线函数名或装饰器: {node.name}")
        if isinstance(node, (ast.Global, ast.Nonlocal, ast.ClassDef,
                             ast.AsyncFunctionDef, ast.Await,
                             ast.Yield, ast.YieldFrom, ast.With, ast.AsyncWith,
                             ast.Delete)):
            raise PluginSecurityError(f"禁止语句/语法: {type(node).__name__}")

    return evaluate, meta, imports


def _safe_import(name: str, globals=None, locals=None, fromlist=(), level=0):
    """受限 __import__：AST 已扫描过，这里做运行时二次防御。"""
    root = name.split(".")[0]
    if level or root not in _SAFE_MODULE_NAMES:
        raise PluginSecurityError(f"运行时 import 被拒绝: {name}")
    return _SAFE_MODULES[root]


# IMPORT_NAME 字节码从 __builtins__ 取 __import__；插件源码无法直接引用该双下划线名
# （_scan_ast 已拒绝），故仅作为受限 import 的内部通道暴露。
_SAFE_BUILTINS["__import__"] = _safe_import


# ── 确定性随机源：只用 state 内容定种子 ────────────────────────────────
_thread_state = threading.local()


def _state_rng(key: str = ""):
    """返回由当前 state 内容与 key 决定的随机源（同局面同结果）。"""
    state = getattr(_thread_state, "state", None) or {}
    try:
        from core.engine import state_rng as _engine_state_rng  # 宿主侧延迟导入
        return _engine_state_rng(state, key)
    except Exception:
        # 独立加载（无 core 包在 sys.path）时的等价兜底，保持确定性语义。
        import hashlib
        import random
        payload = json.dumps(state, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), default=str)
        seed = int.from_bytes(hashlib.sha256(
            (payload + "\x00" + str(key)).encode("utf-8")).digest()[:8], "big")
        return random.Random(seed)


# ── 超时熔断 ──────────────────────────────────────────────────────────
_fuse_state = threading.local()


def _alarm_handler(signum, frame):
    # 清理阶段抑制迟到的 SIGALRM：避免它覆盖已产生的受控超时错误。
    if getattr(_fuse_state, "suppress", False):
        return
    raise PluginTimeout()


def _run_with_timeout(fn: Callable, params: dict, state: dict, ctx: Any,
                      timeout_ms: int, plugin_id: str) -> Any:
    """主线程用 signal 硬熔断；非主线程用 settrace 逐行检查（择一，避免双源竞争）。"""
    timeout_s = max(0.001, timeout_ms / 1000.0)
    deadline = time.monotonic() + timeout_s
    use_signal = threading.current_thread() is threading.main_thread()

    def tracer(frame, event, arg):
        if getattr(_fuse_state, "suppress", False):
            return None
        if time.monotonic() > deadline:
            raise PluginTimeout()
        return tracer

    _fuse_state.suppress = False
    old_handler = None
    old_timer = None
    prev_trace = sys.gettrace()
    timed_out = False
    try:
        if use_signal:
            old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
            old_timer = signal.setitimer(signal.ITIMER_REAL, timeout_s)
        else:
            sys.settrace(tracer)
        return fn(params, state, ctx)
    except PluginTimeout:
        timed_out = True       # 不在 except 内 raise：清理后再转成受控错误
    finally:
        # 先抑制所有迟到信号/追踪事件，再做清理，确保受控错误不被替换。
        _fuse_state.suppress = True
        sys.settrace(prev_trace)
        if use_signal:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)
            if old_timer and old_timer[0] > 0:
                signal.setitimer(signal.ITIMER_REAL, old_timer[0], old_timer[1])
    if timed_out:
        raise PluginExecutionError(
            plugin_id, "timeout", f"evaluate 超过 {timeout_ms}ms 时间上限，已熔断")


# ── params_schema 最小校验（type / required）───────────────────────────
def _validate_schema(plugin_id: str, schema: Any, params: dict) -> None:
    if not isinstance(schema, dict) or not isinstance(params, dict):
        return
    required = schema.get("required")
    if isinstance(required, list):
        for key in required:
            if key not in params:
                raise PluginExecutionError(
                    plugin_id, "schema", f"缺少必填参数 {key}")
    props = schema.get("properties")
    if not isinstance(props, dict):
        return
    _TYPE_CHECKS = {
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
    }
    for key, spec in props.items():
        if key not in params or not isinstance(spec, dict):
            continue
        check = _TYPE_CHECKS.get(spec.get("type"))
        if check and not check(params[key]):
            raise PluginExecutionError(
                plugin_id, "schema",
                f"参数 {key} 类型应为 {spec['type']}，实际 {type(params[key]).__name__}")


# ── 宿主本体 ──────────────────────────────────────────────────────────
class PluginHost:
    """注册门禁 + 受限加载 + 沙箱调用。构造即扫描 registry.json，失败逐一记录不抛。"""

    def __init__(self, compiled: Optional[dict] = None, plugin_dir: Any = None,
                 game_id: str = "xiangqi", timeout_ms: int = 200):
        self.compiled: dict = compiled or {}
        self.game_id = game_id
        self.timeout_ms = int(timeout_ms)
        self.plugin_dir: Path = self._resolve_dir(plugin_dir)
        self.handlers: Dict[str, Callable] = {}
        self.meta: Dict[str, dict] = {}
        self.errors: List[Dict[str, str]] = []
        self._namespaces: Dict[str, dict] = {}
        self._load_all()

    # ── 路径解析（显式 > compiled 提示 > 环境变量 > 模块相对目录）────
    def _resolve_dir(self, plugin_dir: Any) -> Path:
        if plugin_dir:
            return Path(plugin_dir).resolve()
        hint = (self.compiled.get("plugin_dir")
                or self.compiled.get("plugins_dir")
                or self.compiled.get("plugins"))
        if isinstance(hint, str) and hint:
            return Path(hint).resolve()
        env = os.environ.get("CHESS_PLUGIN_DIR")
        if env:
            return Path(env).resolve()
        # v3 包位于 games/<game>/v3/，上一级即 games/<game>/。
        return (Path(__file__).resolve().parent.parent / "plugins").resolve()

    def _record(self, plugin_id: str, kind: str, detail: str) -> None:
        self.errors.append({"plugin": plugin_id, "kind": kind, "detail": detail})

    # ── 加载 registry.json 中的每个已注册插件 ─────────────────────────
    def _load_all(self) -> None:
        registry_path = self.plugin_dir / "registry.json"
        if not registry_path.is_file():
            return  # 未注册任何插件是正常态（标准象棋不需要插件）
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
        except Exception as exc:
            self._record("<registry>", "contract", f"registry.json 解析失败: {exc}")
            return
        entries = registry.get("plugins") if isinstance(registry, dict) else None
        if not isinstance(entries, dict):
            self._record("<registry>", "contract", "registry.json 的 plugins 必须是对象")
            return

        # 与 game.json 顶层 plugins_registry 交叉核对（若调用方透传了 game 快照）。
        game_registry = None
        game_hint = self.compiled.get("game")
        if isinstance(game_hint, dict):
            game_registry = game_hint.get("plugins_registry")

        base = self.plugin_dir.resolve()
        for pid, entry in entries.items():
            try:
                self._load_one(pid, entry, base, game_registry)
            except PluginExecutionError as exc:
                self._record(pid, exc.kind, exc.detail)
            except PluginSecurityError as exc:
                self._record(pid, "security", str(exc))
            except Exception as exc:
                self._record(pid, "runtime", f"{type(exc).__name__}: {exc}")

    def _load_one(self, pid: str, entry: Any, base: Path, game_registry: Any) -> None:
        if not isinstance(pid, str) or not _PLUGIN_ID_RE.match(pid):
            raise PluginExecutionError(pid, "contract", "插件 id 非法")
        if not isinstance(entry, dict):
            raise PluginExecutionError(pid, "contract", "注册项必须是对象")
        if entry.get("id") != pid:
            raise PluginExecutionError(pid, "contract",
                                       f"注册项 id={entry.get('id')!r} 与键 {pid!r} 不一致")
        provides = entry.get("provides")
        if provides not in ALLOWED_PROVIDES:
            raise PluginExecutionError(pid, "contract", f"provides 非法: {provides!r}")
        if game_registry is not None:
            if not isinstance(game_registry, list) or pid not in game_registry:
                raise PluginExecutionError(pid, "contract",
                                           "plugin:<id> 未在 game.json 顶层 plugins_registry 登记")

        file_name = entry.get("file")
        if (not isinstance(file_name, str) or not _PLUGIN_FILE_RE.match(file_name)
                or ".." in file_name or "/" in file_name or "\\" in file_name):
            raise PluginExecutionError(pid, "contract", f"file 非法: {file_name!r}")
        src_path = (base / file_name).resolve()
        if src_path.parent != base:
            raise PluginExecutionError(pid, "security", "插件文件路径越出 plugins 目录")
        if not src_path.is_file():
            raise PluginExecutionError(pid, "contract", f"插件源文件不存在: {file_name}")

        source = src_path.read_text(encoding="utf-8")   # 只读加载：只增不改
        fn, meta, imports = self._compile_source(pid, source, str(src_path))
        if meta.get("id") != pid:
            raise PluginExecutionError(
                pid, "contract",
                f"PLUGIN_META.id={meta.get('id')!r} 与注册 id={pid!r} 不一致")
        if meta.get("provides") not in ALLOWED_PROVIDES:
            raise PluginExecutionError(pid, "contract",
                                       f"PLUGIN_META.provides 非法: {meta.get('provides')!r}")
        if meta.get("provides") != provides:
            raise PluginExecutionError(
                pid, "contract",
                f"PLUGIN_META.provides={meta.get('provides')!r} 与注册项 {provides!r} 不一致")
        if not isinstance(meta.get("params_schema"), dict):
            raise PluginExecutionError(pid, "contract", "PLUGIN_META.params_schema 必须是对象")

        self.meta[pid] = meta
        self._namespaces[pid] = {
            "__builtins__": dict(_SAFE_BUILTINS),
            "__name__": f"v3_plugin_{pid}",
            "__import__": _safe_import,
            "state_rng": _state_rng,
            **{name: _SAFE_MODULES[name] for name in imports},
        }
        schema = meta["params_schema"]

        def invoke(params, state, ctx, _pid=pid, _fn=fn, _schema=schema):
            return self._invoke(_pid, _fn, _schema, params, state, ctx)

        self.handlers[pid] = invoke

    @staticmethod
    def _compile_source(plugin_id: str, source: str, filename: str):
        try:
            tree = ast.parse(source, filename=filename, mode="exec")
        except SyntaxError as exc:
            raise PluginSecurityError(f"插件语法错误: {exc}")
        evaluate_node, meta, imports = _scan_ast(tree, plugin_id)
        # 只保留 PLUGIN_META 赋值 + 顶层函数（helper 亦可用），剔除其余顶层副作用语句。
        # 保留下来的每个节点都已通过 _scan_ast 的递归白名单检查。
        safe_body = [
            n for n in tree.body
            if isinstance(n, ast.FunctionDef)
            or (isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "PLUGIN_META"
                        for t in n.targets))
        ]
        module = ast.Module(body=safe_body, type_ignores=[])
        ast.fix_missing_locations(module)
        code = compile(module, filename, "exec")
        ns: Dict[str, Any] = {
            "__builtins__": dict(_SAFE_BUILTINS),
            "__name__": f"v3_plugin_{plugin_id}",
            "__import__": _safe_import,
            "state_rng": _state_rng,
            **{name: _SAFE_MODULES[name] for name in imports},
        }
        exec(code, ns)   # noqa: S102 - 已通过 AST 白名单 + 受限 builtins 沙箱
        fn = ns.get("evaluate")
        if not callable(fn):
            raise PluginSecurityError("evaluate 未成功定义")
        return fn, ns.get("PLUGIN_META"), imports

    # ── 沙箱调用 ──────────────────────────────────────────────────────
    def _invoke(self, plugin_id: str, fn: Callable, schema: dict,
                params: dict, state: dict, ctx: Any) -> Any:
        _validate_schema(plugin_id, schema, params)
        # 注入确定性随机源：插件只能通过 state_rng(key) 或 ctx.state_rng(key) 取随机数。
        _thread_state.state = state
        if ctx is not None and not hasattr(ctx, "state_rng"):
            try:
                ctx.state_rng = _state_rng
            except Exception:
                pass
        try:
            return _run_with_timeout(
                fn, params, state, ctx, self.timeout_ms, plugin_id)
        finally:
            _thread_state.state = None

    def evaluate(self, plugin_id: str, params: dict, state: dict, ctx: Any) -> Any:
        """公开入口：未注册 / 加载失败的插件一律抛 PluginExecutionError。"""
        fn = self.handlers.get(plugin_id)
        if fn is None:
            raise PluginExecutionError(
                plugin_id, "contract", "未注册或加载失败（不在沙箱 handler 表中）")
        return fn(params, state, ctx)

    def summary(self) -> Dict[str, Any]:
        """供测试/诊断读取的快照。"""
        return {
            "plugin_dir": str(self.plugin_dir),
            "timeout_ms": self.timeout_ms,
            "loaded": sorted(self.handlers),
            "errors": list(self.errors),
        }


__all__ = ["PluginHost", "PluginSecurityError", "PluginTimeout",
           "PluginExecutionError", "ALLOWED_PROVIDES"]
