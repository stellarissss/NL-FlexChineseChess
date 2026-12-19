"""表达式编译：JSON 表达式 → Python 闭包（node(env) -> value）。

语法（六条）：
  1. 字面量（数字/字符串/布尔/null）求值为自身；JSON 数组 [e1,e2] → 逐项求值成列表。
  2. **单键对象 = 调用**：{"名字": 参数}。参数是数组 → 按位置传参；是对象且键全是形参名
     → 按名传参；否则 → 单个参数。
  3. {"var": "a.b.c"} / {"var": ["a.b", 默认值]}：取变量（点路径，数字段做下标）。
  4. {"let": {"bind": {名: 表达式}, "in": 表达式}}：局部绑定（顺序绑定，后面的看得见前面的）。
  5. {"if": [条件, 成立值, 否则值]}：三分支（短路求值）。
  6. 多键对象（或键以 $ 开头）→ 记录字面量，逐值求值（$ 仅标记键名，键原样保留；值照常参与求值）。

「代码实参」：谓词算子（filter/map/any/all/count/sum/reduce/find/take_while/drop_while/
index_of/sort/for_each/simulate）与 def 的 `code` 形参，实参不立即求值而是包成函数值：
  · 实参写成 {"var": x} / {"lambda": ...} → 直接求值得到函数值（可用于传递谓词）；
  · 实参写成普通表达式 → 自动包成函数值，调用时绑定 it / idx / acc（+ dest=it）；
  · 实参写成数组 → 视为多个条件全都要成立（{"and": [...]}）；
    **要在这里返回列表字面量（如坐标对 [x, y]）必须写 {"list": [e1, e2]}**，
    直接写裸数组会被当成 and，结果是布尔串而不是列表（QA-LIVE-003 C2 实案）。
  · 实参写成 null / {} → 恒真。

变量作用域（编译期校验）：{"var": "名字"} 的首段名字必须是「根作用域已知名」
（ROOT_SCOPE_NAMES：state/board/side/actor/opponent/pieces/vars/turn/move_history/
game/self/dest/from/captured/action/piece_type/it/idx/acc）或当前可见的本地绑定
（def 形参 / lambda 形参 / let 绑定，含嵌套作用域）。都不认识 → E_REF_UNRESOLVED
（带 path + 最相近名字建议）。以前未知名静默得 null，会把 goal 写恒假/恒真（同 C2 实案）。

数值算子类型（运行期校验，ENG-P0-022）：+ - * / % min max abs floor 与 < <= > >= 只接
数字/null/bool；操作数是列表/记录/字符串 → LangError（含算子名 + 实际类型 + 修法提示）。
列表要计数先写 {"len": …}（take_while/filter/map/ray/slice 返回的是列表），拼接列表用
concat、拼接字符串用 cat。== != 仍为宽松比较（可判列表相等）。快路径与 ops.py 同口径。
"""
from __future__ import annotations

import difflib
import operator as _op
from typing import Any, Callable, Dict, List, Optional, Sequence

from .geometry import sym_expand as _sym_expand
from .ops import OPS, SPECIAL_FORMS, _num, _num_args, _seq
from .runtime import Env, Fn, LangError, lookup as _env_lookup

_TRUE_FN = Fn(lambda env: True, None)
_MISSING = object()

# 根作用域已知名：与 core/lang/engine.py 的**实际绑定**一一对应（改引擎绑定必须同步这里）。
#   _root()                  state / board / side / actor / opponent / pieces / vars / turn /
#                            move_history / game
#   _eval_moves / moves 求值  self / side
#   _place_targets 求值       side / piece_type
#   turn.legal / _action_legal action
#   effects 的绑定            side / actor / opponent / self / dest / from / captured
#   谓词 / 折叠（Fn.call_it）  it / idx / acc（apply 的 dest=it 见 game.json 的 when 传参）
# 注意：action 只在 turn.legal / 动作合法性判定里有绑定；effects 里要用 dest / self。
ROOT_SCOPE_NAMES = frozenset({
    "state", "board", "side", "actor", "opponent", "pieces", "vars", "turn",
    "move_history", "game",
    "self", "dest", "from", "captured", "action", "piece_type",
    "it", "idx", "acc",
})

# 最常被写错的别名（给 E_REF_UNRESOLVED 的建议用，不参与求值）
_VAR_ALIASES = {
    "other": "opponent", "enemy": "opponent", "rival": "opponent",
    "me": "self", "myself": "self", "piece": "self",
    "to": "dest", "target": "dest", "dst": "dest",
    "src": "from", "origin": "from",
    "player": "actor", "who": "actor",
    "current_side": "side", "turn_side": "side",
    "actions": "action", "act": "action",
}


def _truthy(v) -> bool:
    if v is None or v is False:
        return False
    if isinstance(v, (list, tuple, dict, str)):
        return len(v) > 0
    return bool(v)


class DefSpec:
    """defs 里的一条定义：名字 + 形参 + 代码形参 + 已编译的 body。"""

    __slots__ = ("name", "params", "code", "doc", "body", "mutates", "calls", "path")

    def __init__(self, name: str, params: Sequence[str], code: Sequence[str],
                 doc: str, path: str):
        self.name = name
        self.params = tuple(params)
        self.code = frozenset(code)
        self.doc = doc or ""
        self.body: Optional[Callable] = None
        self.mutates = False
        self.calls: List[tuple] = []          # [(被调用 def 名, path)]
        self.path = path

    def signature(self) -> str:
        return ", ".join(p + ("*" if p in self.code else "") for p in self.params)


class ExprCtx:
    """编译上下文：错误聚合 + defs 表 + 当前位置（读/写模式）+ 词法作用域栈。"""

    def __init__(self, errors: List[dict], defs: Dict[str, DefSpec],
                 mode: str = "read", max_depth: int = 40,
                 current_def: Optional[DefSpec] = None,
                 locals_: Sequence[str] = (),
                 warnings: Optional[List[dict]] = None):
        self.errors = errors
        self.warnings = warnings      # 可为 None（只收集错误）——软告警走这里
        self.defs = defs
        self.mode = mode              # read | do | def
        self.max_depth = max_depth
        self.current_def = current_def
        self.mutated = False
        # 作用域栈：栈底是根作用域已知名；上面是 let / lambda / def 形参的局部名
        self.scopes: List[set] = [set(ROOT_SCOPE_NAMES)]
        if locals_:
            self.scopes.append({str(x) for x in locals_})

    def mark_mutated(self) -> None:
        self.mutated = True

    # ── 作用域 ──
    def push_scope(self, names: Sequence[str] = ()) -> None:
        self.scopes.append({str(x) for x in names})

    def add_local(self, name: str) -> None:
        self.scopes[-1].add(str(name))

    def pop_scope(self) -> None:
        if len(self.scopes) > 1:
            self.scopes.pop()

    def known(self, head: str) -> bool:
        for s in self.scopes:
            if head in s:
                return True
        return False

    def known_names(self) -> set:
        out: set = set()
        for s in self.scopes:
            out |= s
        return out

    def err(self, code: str, path: str, constraint: str, suggestion: str,
            example: Any = None) -> None:
        from .errors import make_error
        self.errors.append(make_error(code, path, constraint, suggestion, example))

    def warn(self, code: str, path: str, message: str) -> None:
        if self.warnings is None:
            return
        from .errors import make_warning
        self.warnings.append(make_warning(code, path, message))


def _suggest(name: str, candidates) -> str:
    near = difflib.get_close_matches(str(name), list(candidates), n=3, cutoff=0.5)
    if near:
        return "；是不是想写 " + " / ".join(repr(n) for n in near) + "？"
    return ""


def _var_candidates(head: str, names) -> List[str]:
    """var 未知名时的候选建议：别名表 → 字面相似 → 同首字母（other→opponent 这类）。

    同首字母兜底只在名字够长（≥4）时启用：像 {"var":"a"} 这种短名去猜 acc/actor
    只会误导（更常见的是忘写 def/lambda 形参或漏了 let 绑定），短名交给通用文案。
    """
    out: List[str] = []
    alias = _VAR_ALIASES.get(str(head).lower())
    if alias:
        out.append(alias)
    for n in difflib.get_close_matches(str(head), list(names), n=3, cutoff=0.6):
        if n not in out:
            out.append(n)
    if not out and len(str(head)) >= 4:
        for n in sorted(names):
            if n[:1] == str(head)[:1] and n not in out:
                out.append(n)
    return out[:3]


def _check_var_ref(ctx: "ExprCtx", ref: Any, path: str) -> None:
    """编译期作用域校验：{"var": "名字.路径"} 的首段必须是已知名。

    未知名以前静默得 null（goal 写成恒假/恒真都不报错，QA-LIVE-003 C2 实案：
    goal 里把 opponent 写成 other → 谁都不可能赢）。这里改成硬错误。
    """
    head = str(ref).split(".")[0]
    if ctx.known(head):
        return
    known = ctx.known_names()
    cand = _var_candidates(head, known)
    if cand:
        sug = ("改成 " + " / ".join(repr(c) for c in cand) +
               "；若这是你自己造的名字，先用 let 绑定或用 def / lambda 形参声明它。")
    else:
        sug = ("名字是有限清单，不能自己造：改成根作用域已知名（side/actor/opponent/pieces/self/"
               "dest/from/captured/action/it/idx/…）之一；若本意是形参或局部名，"
               "请检查 def / lambda 形参是否声明、或先用 let 绑定它。")
    ctx.err("E_REF_UNRESOLVED", path,
            f"var 引用了当前作用域里不存在的名字 {head!r}：求值恒为 null，"
            f"条件会静默变成恒假/恒真（goal / 走法 / 落点都会整体失效）",
            sug,
            {"var": cand[0] if cand else "side"})


# ── 变量取值 ──────────────────────────────────────────────────────
def _make_var(path_str: str, default_node: Optional[Callable]):
    """编译 var：单名走「.get(名字, 哨兵)」一遍查找，点路径预拆成键表。

    作用域链仍是链（没有静态作用域分析）：名字在谁身上就取谁；取不到才回落
    默认值。哨兵用于区分「键不存在」与「键存在且值为 null」。
    """
    parts = str(path_str).split(".")
    head = parts[0]
    keys = tuple(int(k) if k.isdigit() else k for k in parts[1:])
    miss = _MISSING

    if not keys:
        if default_node is None:
            def node_plain(env, _h=head, _miss=miss):
                e = env
                while e is not None:
                    val = e.vars.get(_h, _miss)
                    if val is not _miss:
                        return val
                    e = e.parent
                return None
            return node_plain

        def node_plain_def(env, _h=head, _miss=miss, _d=default_node):
            e = env
            while e is not None:
                val = e.vars.get(_h, _miss)
                if val is not _miss:
                    return val
                e = e.parent
            return _d(env)
        return node_plain_def

    if default_node is None:
        def node(env, _h=head, _keys=keys, _miss=miss):
            e = env
            while e is not None:
                val = e.vars.get(_h, _miss)
                if val is not _miss:
                    break
                e = e.parent
            else:
                return None
            for k in _keys:
                if val is None:
                    return None
                if isinstance(val, dict):
                    if k not in val:
                        return None
                    val = val[k]
                elif isinstance(k, int) and isinstance(val, (list, tuple, str)):
                    try:
                        val = val[k]
                    except IndexError:
                        return None
                else:
                    return None
            return val
        return node

    def node_def(env, _h=head, _keys=keys, _miss=miss, _d=default_node):
        e = env
        while e is not None:
            val = e.vars.get(_h, _miss)
            if val is not _miss:
                break
            e = e.parent
        else:
            return _d(env)
        for k in _keys:
            if val is None:
                return _d(env)
            if isinstance(val, dict):
                if k not in val:
                    return _d(env)
                val = val[k]
            elif isinstance(k, int) and isinstance(val, (list, tuple, str)):
                try:
                    val = val[k]
                except IndexError:
                    return _d(env)
            else:
                return _d(env)
        return val
    return node_def


# ── 调用节点 ──────────────────────────────────────────────────────
def _make_call(fn: Callable, arg_fns: Sequence[Callable], name: str = "") -> Callable:
    """算子调用节点：热点算子走内联快路径（少一层元组分配 + 算子函数调用）。

    name 只用于查快路径表；查不到就走通用路径（语义与 ops.py 完全一致，
    快路径只是把同一语义内联，不改变任何行为）。
    """
    n = len(arg_fns)
    if name:
        fast = _fast_op(name, arg_fns)
        if fast is not None:
            return fast
    if n == 0:
        return lambda env: fn(env, ())
    if n == 1:
        a0 = arg_fns[0]
        return lambda env: fn(env, (a0(env),))
    if n == 2:
        a0, a1 = arg_fns
        return lambda env: fn(env, (a0(env), a1(env)))
    if n == 3:
        a0, a1, a2 = arg_fns
        return lambda env: fn(env, (a0(env), a1(env), a2(env)))
    if n == 4:
        a0, a1, a2, a3 = arg_fns
        return lambda env: fn(env, (a0(env), a1(env), a2(env), a3(env)))

    def node(env):
        return fn(env, tuple(f(env) for f in arg_fns))
    return node


def _seq_iter(v):
    """算子里的「可迭代序列」口径（与 ops._seq 一致：null→空，dict→键，单值→[值]）。"""
    if v is None:
        return ()
    if isinstance(v, (list, tuple)):
        return v
    if isinstance(v, dict):
        return list(v)
    if isinstance(v, str):
        return v
    return (v,)


def _view_of(env):
    """取当前求值位置的棋盘视图（st 命中 rt.view 是绝大多数情况，避免一次查表）。"""
    st = env.st
    rt = env.rt
    v = rt.view
    if st is None or st is v.state:
        return v
    vv = getattr(st, "view", None)
    if vv is not None:
        return vv
    return rt.view_for(st)


def _fast_op(name: str, args: Sequence[Callable]) -> Optional[Callable]:
    """热点内核算子的内联实现（与 ops.py 语义逐条一致）。无对应快路径返回 None。"""
    n = len(args)
    # ── 列表构造：{"list": [e1, e2, …]}（不是「代码实参裸数组 = and」那套语义）──
    if name == "list":
        if n == 0:
            return lambda env: []
        if n == 1:
            a0 = args[0]
            return lambda env: [a0(env)]
        if n == 2:
            a0, a1 = args[0], args[1]
            return lambda env: [a0(env), a1(env)]
        return lambda env: [f(env) for f in args]
    # ── 棋盘几何（走法生成最热的一组）──
    if name == "piece_at" and n == 1:
        p0 = args[0]
        return lambda env: _view_of(env).piece_at(p0(env))
    if name == "in_bounds" and n == 1:
        p0 = args[0]
        return lambda env: _view_of(env).in_bounds(p0(env))
    if name == "ray" and n in (2, 3, 4):
        p0, d0 = args[0], args[1]
        if n == 2:
            return lambda env: _view_of(env).ray(p0(env), d0(env), None)
        m0 = args[2]
        if n == 3:
            def _ray3(env):
                v = _view_of(env)
                res = v.ray(p0(env), d0(env), m0(env))
                env.rt.charge(1)
                return res
            return _ray3
        pt0 = args[3]

        def _ray4(env):
            v = _view_of(env)
            res = v.ray(p0(env), d0(env), m0(env), bool(pt0(env)))
            env.rt.charge(1)
            return res
        return _ray4
    if name == "region" and n in (1, 2):
        nm0 = args[0]
        if n == 1:
            def _reg1(env):
                v = _view_of(env)
                return v.region_cells(nm0(env), _env_lookup(env, "side"))
            return _reg1
        s0 = args[1]

        def _reg2(env):
            v = _view_of(env)
            side = s0(env)
            if side is None:
                side = _env_lookup(env, "side")
            return v.region_cells(nm0(env), side)
        return _reg2
    if name == "in_region" and n in (2, 3):
        pos0, nm0 = args[0], args[1]
        if n == 2:
            def _inreg2(env):
                pos = pos0(env)
                if not isinstance(pos, (list, tuple)) or len(pos) != 2:
                    return False
                v = _view_of(env)
                try:
                    return (int(pos[0]), int(pos[1])) in v.board.region_set(
                        nm0(env), _env_lookup(env, "side"))
                except (TypeError, ValueError):
                    return False
            return _inreg2
        s0 = args[2]

        def _inreg3(env):
            pos = pos0(env)
            if not isinstance(pos, (list, tuple)) or len(pos) != 2:
                return False
            v = _view_of(env)
            side = s0(env)
            if side is None:
                side = _env_lookup(env, "side")
            try:
                return (int(pos[0]), int(pos[1])) in v.board.region_set(nm0(env), side)
            except (TypeError, ValueError):
                return False
        return _inreg3
    if name == "neighbors" and n in (1, 2):
        p0 = args[0]
        if n == 1:
            return lambda env: _view_of(env).neighbors(p0(env), "orth")
        m0 = args[1]

        def _nb2(env):
            mode = m0(env)
            return _view_of(env).neighbors(p0(env), "orth" if mode is None else str(mode))
        return _nb2
    if name == "sym_expand" and n in (2, 3):
        def _sym(env):
            to = args[0](env)
            if n == 3:
                block, sym = args[1](env), args[2](env)
            else:
                b = args[1](env)
                if isinstance(b, str) and b in ("none", "rotate4", "rotate4_mirror",
                                                "rotate8", "mirror_x", "mirror_y", "mirror"):
                    block, sym = None, b
                else:
                    block, sym = b, "none"
            if not isinstance(to, (list, tuple)) or len(to) != 2:
                return []
            try:
                return _sym_expand(to, block, str(sym or "none"))
            except ValueError as e:
                raise LangError(str(e))
        return _sym
    if name == "legal_moves" and n == 1:
        p0 = args[0]

        def _lm(env):
            piece = p0(env)
            if not isinstance(piece, dict):
                return []
            rt = env.rt
            if rt.engine is None:
                return []
            rt.charge(1)
            return rt.engine.raw_targets(piece, env)
        return _lm

    # ── 集合算子（谓词循环：省掉一趟算子调用与元组分配）──
    if name in ("any", "all") and n == 2:
        seq0, fn0 = args[0], args[1]
        want = (name == "any")

        def _quant(env, _seq=seq0, _fn=fn0, _want=want):
            seq = _seq(env)
            fn = _fn(env)
            if not isinstance(fn, Fn):
                return not _want
            ci = fn.call_it
            rt = env.rt
            for i, it in enumerate(_seq_iter(seq)):
                if (i & 31) == 0:
                    rt.charge(1)
                if bool(ci(it, i)) is _want:
                    return _want
            return not _want
        return _quant
    if name in ("filter", "map", "find") and n == 2:
        seq0, fn0 = args[0], args[1]

        def _iterop(env, _seq=seq0, _fn=fn0, _name=name):
            seq = _seq(env)
            fn = _fn(env)
            if not isinstance(fn, Fn):
                return None if _name == "find" else []
            ci = fn.call_it
            rt = env.rt
            out = [] if _name != "find" else None
            for i, it in enumerate(_seq_iter(seq)):
                if (i & 31) == 0:
                    rt.charge(1)
                r = ci(it, i)
                if _name == "map":
                    out.append(r)
                elif r:
                    if _name == "filter":
                        out.append(it)
                    else:
                        return it
            return out
        return _iterop
    if name == "count" and n in (1, 2):
        if n == 1:
            seq0 = args[0]
            return lambda env: len(_seq(seq0(env)))
        seq0, fn0 = args[0], args[1]

        def _cnt(env, _seq=seq0, _fn=fn0):
            seq = _seq(env)
            fn = _fn(env)
            if not isinstance(fn, Fn):
                return 0
            ci = fn.call_it
            rt = env.rt
            k = 0
            for i, it in enumerate(_seq_iter(seq)):
                if (i & 31) == 0:
                    rt.charge(1)
                if ci(it, i):
                    k += 1
            return k
        return _cnt
    if name == "sum" and n in (1, 2):
        if n == 1:
            seq0 = args[0]

            def _sum1(env, _seq=seq0):
                total = 0
                for v in _seq_iter(_seq(env)):
                    total += _num(v)
                return total
            return _sum1
        seq0, fn0 = args[0], args[1]

        def _sum2(env, _seq=seq0, _fn=fn0):
            seq = _seq(env)
            fn = _fn(env)
            if not isinstance(fn, Fn):
                return 0
            ci = fn.call_it
            total = 0
            for i, it in enumerate(_seq_iter(seq)):
                total += _num(ci(it, i))
            return total
        return _sum2
    if n == 1:
        a = args[0]
        if name == "not":
            return lambda env: not a(env)
        if name == "abs":
            # 与 ops._o_abs 同口径：_num_args 拒绝列表/记录/字符串（ENG-P0-022）
            return lambda env: abs(_num_args("abs", (a(env),))[0])
        if name == "-":
            return lambda env: -_num_args("-", (a(env),))[0]
        if name == "len":
            def _len(env):
                x = a(env)
                if x is None:
                    return 0
                try:
                    return len(x)
                except TypeError:
                    return 0
            return _len
        return None
    if n != 2:
        return None
    a, b = args
    if name == "==":
        return lambda env: a(env) == b(env)
    if name == "!=":
        return lambda env: a(env) != b(env)
    if name in ("<", "<=", ">", ">="):
        # 整数（最常见的比较对象）直接比；其余走 ops._num_args 严格口径
        # （列表/记录/字符串参与比大小 → LangError，ENG-P0-022）
        _cmp = {"<": _op.lt, "<=": _op.le, ">": _op.gt, ">=": _op.ge}[name]

        def _compare(env, _f=_cmp, _nm=name):
            x = a(env)
            y = b(env)
            if type(x) is int and type(y) is int:
                return _f(x, y)
            nx, ny = _num_args(_nm, (x, y))
            return _f(nx, ny)
        return _compare
    if name == "+":
        def _add(env):
            x = a(env)
            y = b(env)
            if type(x) is int and type(y) is int:
                return x + y
            # 不做列表/字符串拼接（拼接用 concat / cat）；列表计数先 {"len": …}
            nx, ny = _num_args("+", (x, y))
            return nx + ny
        return _add
    if name == "-":
        def _sub(env):
            x = a(env)
            y = b(env)
            if type(x) is int and type(y) is int:
                return x - y
            nx, ny = _num_args("-", (x, y))
            return nx - ny
        return _sub
    if name == "*":
        def _mul(env):
            x = a(env)
            y = b(env)
            if type(x) is int and type(y) is int:
                return x * y
            nx, ny = _num_args("*", (x, y))
            return nx * ny
        return _mul
    if name == "/":
        def _div(env):
            nx, ny = _num_args("/", (a(env), b(env)))
            if ny == 0:
                return 0
            return nx / ny
        return _div
    if name == "%":
        def _mod(env):
            nx, ny = _num_args("%", (a(env), b(env)))
            if ny == 0:
                return 0
            return nx % ny
        return _mod
    if name == "min":
        def _min(env):
            x = a(env)
            y = b(env)
            if type(x) is int and type(y) is int:
                return x if x < y else y
            nx, ny = _num_args("min", (x, y))
            return nx if nx < ny else ny
        return _min
    if name == "max":
        def _max(env):
            x = a(env)
            y = b(env)
            if type(x) is int and type(y) is int:
                return x if x > y else y
            nx, ny = _num_args("max", (x, y))
            return nx if nx > ny else ny
        return _max
    if name == "in":
        def _in(env):
            x = a(env)
            seq_ = b(env)
            if seq_ is None:
                return False
            if isinstance(seq_, str):
                return x is not None and str(x) in seq_
            try:
                return x in seq_
            except TypeError:
                return False
        return _in
    if name == "index":
        def _index(env):
            target = a(env)
            key = b(env)
            if isinstance(target, dict):
                return target.get(key) if isinstance(key, str) else None
            seq_ = _seq(target)
            try:
                return seq_[int(_num(key))]
            except (IndexError, TypeError, ValueError):
                return None
        return _index
    return None


def _compile_record(spec: dict, ctx: "ExprCtx", path: str, mode: str, depth: int,
                    allow_mutate: bool) -> Callable:
    """强制把对象当记录字面量编译（键不当作算子名）。"""
    fields = []
    for k, v in spec.items():
        if str(k).startswith("$"):
            fields.append((k, compile_expr(v, ctx, f"{path}.{k}", mode, depth + 1, allow_mutate)))
        else:
            fields.append((k, compile_expr(v, ctx, f"{path}.{k}", mode, depth, allow_mutate)))

    def record(env, _fields=tuple(fields)):
        return {k: f(env) for k, f in _fields}
    return record


def _wrap_code(arg_node: Callable) -> Callable:
    """把一段已编译表达式包成函数值（延迟求值 + 可携带 it/idx/acc 绑定）。"""
    def mk(env):
        return Fn(arg_node, env)
    return mk


def _const(value) -> Callable:
    return lambda env: value


# ── 主编译入口 ────────────────────────────────────────────────────
def compile_expr(spec: Any, ctx: ExprCtx, path: str,
                 mode: Optional[str] = None, depth: int = 0,
                 allow_mutate: Optional[bool] = None) -> Callable:
    """把 JSON 表达式编译成 node(env)。任何结构问题都记到 ctx.errors，返回安全空节点。"""
    if depth > ctx.max_depth:
        ctx.err("E_SEMANTIC_INVALID", path, "表达式嵌套过深（或 defs 递归）",
                "把公共部分提成 def 或 let，减少嵌套。")
        return _const(None)

    if mode is None:
        mode = ctx.mode
    if allow_mutate is None:
        allow_mutate = (mode in ("do", "def"))

    # ── 字面量 ──
    if spec is None or isinstance(spec, (bool, int, float, str)):
        return _const(spec)

    if isinstance(spec, list):
        items = [compile_expr(x, ctx, f"{path}[{i}]", mode, depth + 1, allow_mutate)
                 for i, x in enumerate(spec)]
        # 短数组（坐标/向量 [x, y] 是最高频形态）专门化：免掉 listcomp 的帧开销
        if len(items) == 2:
            i0, i1 = items
            return lambda env: [i0(env), i1(env)]
        if len(items) == 3:
            i0, i1, i2 = items
            return lambda env: [i0(env), i1(env), i2(env)]
        if len(items) == 4:
            i0, i1, i2, i3 = items
            return lambda env: [i0(env), i1(env), i2(env), i3(env)]
        if not items:
            return _const([])
        return lambda env: [f(env) for f in items]

    if not isinstance(spec, dict):
        ctx.err("E_SCHEMA_TYPE", path, "表达式只能是字面量/数组/对象",
                "把该值改成合法的表达式结构。")
        return _const(None)

    if not spec:
        return _const(None)

    # ── 记录字面量（多键，或单键以 $ 开头）──
    keys = list(spec.keys())
    if len(keys) > 1 or keys[0].startswith("$"):
        fields = []
        for k in keys:
            if k.startswith("$"):
                fields.append((k, compile_expr(spec[k], ctx, f"{path}.{k}", mode,
                                               depth + 1, allow_mutate)))
            else:
                fields.append((k, compile_expr(spec[k], ctx, f"{path}.{k}", mode,
                                               depth + 1, allow_mutate)))

        def record(env, _fields=tuple(fields)):
            return {k: f(env) for k, f in _fields}
        return record

    name = keys[0]
    raw = spec[name]
    sub = f"{path}.{name}"

    # ── 特殊形式 ──
    if name == "var":
        if isinstance(raw, list):
            if not raw:
                ctx.err("E_SCHEMA_REQUIRED", sub, "var 需要变量名",
                        '写成 {"var": "self.position"}。')
                return _const(None)
            default_node = (compile_expr(raw[1], ctx, f"{sub}[1]", mode, depth + 1,
                                         allow_mutate) if len(raw) > 1 else None)
            _check_var_ref(ctx, raw[0], sub)
            return _make_var(str(raw[0]), default_node)
        if not isinstance(raw, str):
            ctx.err("E_SCHEMA_TYPE", sub, "var 的值必须是字符串（点路径）或 [路径, 默认值]",
                    '写成 {"var": "self.position"}。', {"var": "self.position"})
            return _const(None)
        _check_var_ref(ctx, raw, sub)
        return _make_var(raw, None)

    if name == "let":
        if not isinstance(raw, dict) or not isinstance(raw.get("bind"), dict):
            ctx.err("E_SCHEMA_TYPE", sub, 'let 必须是 {"bind": {名字: 表达式}, "in": 表达式}',
                    '写成 {"let": {"bind": {"x": ...}, "in": ...}}。')
            return _const(None)
        # 顺序绑定（后面的看得见前面的，与运行时 Env 逐条写入同序）：编译期同步开作用域
        ctx.push_scope()
        try:
            binds = []
            for k, v in (raw.get("bind") or {}).items():
                node = compile_expr(v, ctx, f"{sub}.bind.{k}", mode, depth + 1, allow_mutate)
                binds.append((str(k), node))
                ctx.add_local(str(k))
            body = compile_expr(raw.get("in"), ctx, f"{sub}.in", mode, depth + 1, allow_mutate)
        finally:
            ctx.pop_scope()

        nb = len(binds)
        if nb == 1:
            (k0, f0) = binds[0]

            def let_node1(env, _k=k0, _f=f0, _body=body):
                e2 = Env({}, env)
                e2.vars[_k] = _f(e2)
                return _body(e2)
            return let_node1

        def let_node(env, _binds=tuple(binds), _body=body):
            e2 = Env({}, env)
            v = e2.vars
            for k, f in _binds:
                v[k] = f(e2)
            return _body(e2)
        return let_node

    if name == "if":
        if not isinstance(raw, list) or len(raw) < 2:
            ctx.err("E_SCHEMA_TYPE", sub, "if 必须是 [条件, 成立值, 否则值]（三分支写全）",
                    '写成 {"if": [条件, 值, 值]}；缺分支返回 null 会静默污染结果。')
            return _const(None)
        cond = compile_expr(raw[0], ctx, f"{sub}[0]", mode, depth + 1, allow_mutate)
        then = compile_expr(raw[1], ctx, f"{sub}[1]", mode, depth + 1, allow_mutate)
        els = (compile_expr(raw[2], ctx, f"{sub}[2]", mode, depth + 1, allow_mutate)
               if len(raw) > 2 else None)

        # 真假口径与 _truthy 完全一致（None/False/0/空容器为假），直接内联省一次函数调用
        def if_node(env, _c=cond, _t=then, _e=els):
            if _c(env):
                return _t(env)
            return _e(env) if _e is not None else None
        return if_node

    if name in ("and", "or"):
        items = raw if isinstance(raw, list) else [raw]
        fns = [compile_expr(x, ctx, f"{sub}[{i}]", mode, depth + 1, allow_mutate)
               for i, x in enumerate(items)]
        if name == "and":
            def and_node(env, _fns=tuple(fns)):
                for f in _fns:
                    if not f(env):
                        return False
                return True
            return and_node

        def or_node(env, _fns=tuple(fns)):
            for f in _fns:
                if f(env):
                    return True
            return False
        return or_node

    if name == "lambda":
        if not isinstance(raw, dict) or "body" not in raw:
            ctx.err("E_SCHEMA_TYPE", sub, 'lambda 必须是 {"params": [...], "body": 表达式}',
                    '写成 {"lambda": {"params": ["x"], "body": ...}}。')
            return _const(None)
        names = tuple(str(p) for p in (raw.get("params") or []))
        ctx.push_scope(names)
        try:
            body = compile_expr(raw.get("body"), ctx, f"{sub}.body", mode, depth + 1,
                                allow_mutate)
        finally:
            ctx.pop_scope()

        def lam_node(env, _names=names, _body=body):
            return Fn(_body, env, _names)
        return lam_node

    # ── 内核算子 ──
    spec_op = OPS.get(name)
    if spec_op is not None:
        args, ok = _bind_args(name, raw, list(spec_op.params), sub, ctx, spec_op.min_args,
                             spec_op.max_args)
        if not ok:
            return _const(None)
        if spec_op.mutates and not allow_mutate:
            ctx.err("E_SEMANTIC_INVALID", sub,
                    f"{name} 是状态写入，只能出现在 effects 的 do 列表里",
                    f"把 {name} 移到 effects[].do；条件/走法/目标必须是纯读的。")
            return _const(None)
        if spec_op.mutates:
            ctx.mark_mutated()
        arg_nodes = []
        for i, (val, aname) in enumerate(args):
            if aname in spec_op.code:
                arg_nodes.append(_code_arg(val, ctx, f"{sub}.{aname}", mode, depth + 1,
                                           allow_mutate))
            elif name == "apply" and aname == "bindings" and isinstance(val, dict):
                # apply 的 bindings 永远是「记录字面量」（单键也是），不能被当成调用
                arg_nodes.append(_compile_record(val, ctx, f"{sub}.{aname}", mode, depth + 1,
                                                 allow_mutate))
            else:
                arg_nodes.append(compile_expr(val, ctx, f"{sub}.{aname}", mode, depth + 1,
                                              allow_mutate))
        return _make_call(spec_op.fn, arg_nodes, name)

    # ── defs 里的自定义原语 ──
    spec_def = ctx.defs.get(name)
    if spec_def is not None:
        if ctx.current_def is not None:
            ctx.current_def.calls.append((name, sub))
        # 形参可以少给（省略即未绑定/null；象棋 defs 的 side/land 就是这么写的），
        # 但「按名传参写错名字」必须是硬错误 —— 否则会静默落到单参数分支变成错数据。
        if isinstance(raw, dict) and raw and not all(k in spec_def.params for k in raw):
            unknown = [str(k) for k in raw if k not in spec_def.params]
            ctx.err("E_SCHEMA_TYPE", sub,
                    f"{name} 的参数名不认识：{', '.join(unknown)}；"
                    f"可用形参：{', '.join(spec_def.params) or '（无参数）'}",
                    f"按名传参只写形参名；要传一整个对象当单个参数，请写成数组 [对象]。",
                    {k: "…" for k in list(spec_def.params)[:8]} or None)
            return _const(None)
        args, ok = _bind_args(name, raw, list(spec_def.params), sub, ctx, 0,
                              len(spec_def.params))
        if not ok:
            return _const(None)
        provided = {aname: val for val, aname in args}
        param_nodes: List[tuple] = []
        for pname in spec_def.params:
            if pname in provided:
                val = provided[pname]
                if pname in spec_def.code:
                    param_nodes.append((pname, _code_arg(val, ctx, f"{sub}.{pname}", mode,
                                                         depth + 1, allow_mutate)))
                else:
                    param_nodes.append((pname, compile_expr(val, ctx, f"{sub}.{pname}", mode,
                                                            depth + 1, allow_mutate)))
            elif pname in spec_def.code:
                param_nodes.append((pname, _const(_TRUE_FN)))
        # 结构错误之外的「多余实参」已在 _bind_args 里报
        return _make_def_call(spec_def, param_nodes, ctx, sub, mode)

    # ── 未知名字 ──
    known = list(OPS) + list(SPECIAL_FORMS) + list(ctx.defs)
    ctx.err("E_PRIMITIVE_UNKNOWN", sub,
            f"未知算子/定义 {name!r}；只有内核算子 + 你在 defs 里定义过的名字能调用",
            f"改名为已知名字之一，或在 game.json 的 defs 里定义 {name!r}。"
            f"{_suggest(name, known)}",
            {"filter": [{"var": "pieces"}, {"==": [{"var": "it.side"}, {"var": "side"}]}]})
    return _const(None)


def _make_def_call(spec_def: DefSpec, param_nodes: List[tuple], ctx: ExprCtx,
                   path: str, mode: str) -> Callable:
    # 注意：body 必须**晚绑定**（运行期从 spec_def 上取），原因有二：
    #   1) defs 允许前向引用（in_check 可以调用排在后面的 facing）；
    #   2) 测试/热改可以只替换 defs[name].body 而不必重编译整局。
    if spec_def.mutates and mode == "read":
        ctx.err("E_SEMANTIC_INVALID", path,
                f"定义 {spec_def.name!r} 会写状态，不能用在条件/走法/目标里",
                "把它只放进 effects 的 do 列表；条件判定请调用纯读的定义。")
        return _const(None)
    nodes = tuple(param_nodes)
    np = len(nodes)
    if np == 0:
        def call0(env, _spec=spec_def):
            body = _spec.body
            if body is None:  # 编译失败或未定义的占位，返回空值不崩
                return None
            return body(Env({}, env))
        return call0
    if np == 1:
        k0, f0 = nodes[0]

        def call1(env, _k=k0, _f=f0, _spec=spec_def):
            body = _spec.body
            if body is None:
                return None
            e2 = Env({}, env)
            e2.vars[_k] = _f(env)
            return body(e2)
        return call1
    if np == 2:
        k0, f0 = nodes[0]
        k1, f1 = nodes[1]

        def call2(env, _k0=k0, _f0=f0, _k1=k1, _f1=f1, _spec=spec_def):
            body = _spec.body
            if body is None:
                return None
            e2 = Env({}, env)
            v = e2.vars
            v[_k0] = _f0(env)
            v[_k1] = _f1(env)
            return body(e2)
        return call2

    def call_node(env, _nodes=nodes, _spec=spec_def):
        body = _spec.body
        if body is None:
            return None
        e2 = Env({}, env)
        v = e2.vars
        for k, f in _nodes:
            v[k] = f(env)
        return body(e2)
    return call_node


def _bind_args(name: str, raw: Any, params: List[str], path: str, ctx: ExprCtx,
               min_args: int, max_args: int):
    """把调用实参归一成 [(值, 形参名)]；返回 (args, ok)。"""
    # 0) 无参调用：{"名字": {}} 或 {"名字": null}
    if raw is None or (isinstance(raw, dict) and not raw):
        if min_args > 0:
            ctx.err("E_SCHEMA_REQUIRED", path,
                    f"{name} 缺少必填参数：{', '.join(params[:min_args])}",
                    f"补上 {', '.join(params[:min_args])}。",
                    {k: "…" for k in params[:max_args]})
            return [], False
        return [], True
    # 1) 按名传参：对象且所有键都是形参名
    if isinstance(raw, dict) and raw and all(k in params for k in raw):
        # 按形参声明顺序归一（不能用 dict 迭代顺序：JSON 里按名传参的键序
        # 不保证与形参一致，算子实现是按位置取 a[0]/a[1]… 的）
        args = []
        for k in params:
            if k in raw:
                args.append((raw[k], k))
        if len(args) < min_args:
            missing = [p for p in params[:min_args] if p not in raw]
            ctx.err("E_SCHEMA_REQUIRED", path,
                    f"{name} 缺少必填参数：{', '.join(missing)}",
                    f"补上 {', '.join(missing)}。",
                    {k: "…" for k in params[:max_args]})
            return args, False
        return args, True

    # 2) 按位置传参：数组
    if isinstance(raw, list):
        if len(raw) > max_args:
            ctx.err("E_COMBINATION_INVALID", path,
                    f"{name} 最多接受 {max_args} 个参数，给了 {len(raw)} 个",
                    f"参数表：({', '.join(params)})；多出来的实参请删掉或改成按名传参。")
            return [], False
        if len(raw) < min_args:
            ctx.err("E_SCHEMA_REQUIRED", path,
                    f"{name} 至少需要 {min_args} 个参数，给了 {len(raw)} 个",
                    f"参数表：({', '.join(params)})。")
            return [], False
        args = [(v, params[i] if i < len(params) else f"arg{i}") for i, v in enumerate(raw)]
        return args, True

    # 3) 单个参数
    if max_args < 1:
        ctx.err("E_COMBINATION_INVALID", path, f"{name} 不接受参数", "把参数写成 {} 或省略。")
        return [], False
    if min_args > 1:
        ctx.err("E_SCHEMA_REQUIRED", path,
                f"{name} 至少需要 {min_args} 个参数，给了 1 个",
                f"参数表：({', '.join(params)})；按位置写成数组或按名写成对象。",
                {k: "…" for k in params[:max_args]})
        return [], False
    return [(raw, params[0] if params else "arg0")], True


def _code_arg_array_warning(val: list, ctx: "ExprCtx", path: str) -> None:
    """编译告警：代码实参里的裸数组是「多个条件取与（AND）」的旧语法。

    若数组元素看起来**不像条件**（字面量 / 嵌套数组 / {"list": …}，或清一色
    {"var": …}），多半是「想在这里返回一个数组值（坐标对 [x, y]）」而踩到 and 语义
    —— QA-LIVE-003 C2 黑白棋草稿的 `{"map": [range(8), [{"var":"it"}, {"var":"idx"}]]}`
    就是这么变成一串 true/false 的。软告警、不拦编译（现有 game.json / 夹具里的
    `when: [cond, …]` 全数豁免：那里元素都是算子/def 调用）。
    """
    if ctx.warnings is None or not isinstance(val, list) or len(val) < 2:
        return
    bad = []
    for x in val:
        if isinstance(x, bool):
            continue
        if x is None or isinstance(x, (int, float, str)):
            bad.append("字面量")
        elif isinstance(x, list):
            bad.append("嵌套数组")
        elif isinstance(x, dict) and len(x) == 1 and "list" in x:
            bad.append('{"list": …}')
    if not bad and all(isinstance(x, dict) and len(x) == 1 and "var" in x for x in val):
        bad.append("清一色 var 引用")
    if not bad:
        return
    ctx.warn(
        "W_CODE_ARG_ARRAY_AND", path,
        "代码实参位置的裸数组 = 多个条件取与（等价 {\"and\": [...]}），但这里有 "
        + "、".join(sorted(set(bad)))
        + " 元素：若本意是返回一个数组值（坐标对 [x, y]、格子列表等），裸数组会被当成布尔 "
          "and 求值（得到一串 true/false），请改写成 {\"list\": [e1, e2]}（列表字面量算子）；"
          "若确实是「多个布尔条件都要成立」，可忽略本告警（显式写 {\"and\": [...]} 更清楚）。")


def _code_arg(val: Any, ctx: ExprCtx, path: str, mode: str, depth: int,
              allow_mutate: bool) -> Callable:
    """编译「代码实参」：返回一个求值得到函数值(Fn)的节点。"""
    if val is None or (isinstance(val, dict) and not val):
        return _const(_TRUE_FN)
    if isinstance(val, list):
        # 多个条件写成数组 → 全部成立（注意：不是列表字面量！要返回数组用 {"list": […]}
        _code_arg_array_warning(val, ctx, path)
        inner = compile_expr({"and": val}, ctx, path, mode, depth, allow_mutate)
        return _wrap_code(inner)
    if isinstance(val, dict) and len(val) == 1:
        k = next(iter(val))
        if k in ("var", "lambda"):
            return compile_expr(val, ctx, path, mode, depth, allow_mutate)
    inner = compile_expr(val, ctx, path, mode, depth, allow_mutate)
    return _wrap_code(inner)


__all__ = ["compile_expr", "DefSpec", "ExprCtx"]
