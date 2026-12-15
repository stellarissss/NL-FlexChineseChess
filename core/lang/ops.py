"""v4 内核算子（固定、正交的「语言」——不是棋规枚举）。

每个算子只回答一个通用问题：逻辑 / 比较 / 算术 / 集合 / 字符串 / 棋盘几何 /
状态读写。**任何棋规概念（滑行、夹击、等级、将死、连珠…）都不在这里**，
它们写在 game.json 的 defs 里（见 games/xiangqi/game.json 的起始定义库）。

`code` 标注的形参是「代码参数」：不立即求值，而是包成函数值（Fn）传给算子，
由算子按需以 it/idx/acc 等名字调用（filter/map/any/all/count/sum/reduce/find/
take_while/drop_while/index_of/sort/for_each/simulate）。同一机制也用于 def 的
`code` 参数（见 compile.py），于是「谓词」在 defs 之间可以直接传递。
"""
from __future__ import annotations

import math
import random as _random
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .geometry import Board, View, sym_expand
from .runtime import BudgetExceeded, Env, Fn, LangError, Runtime, lookup


class OpSpec:
    __slots__ = ("name", "params", "code", "min_args", "max_args", "doc", "fn",
                 "mutates")

    def __init__(self, name, params=(), code=(), min_args=None, max_args=None,
                 doc="", fn=None, mutates=False):
        self.name = name
        self.params = tuple(params)
        self.code = frozenset(code)
        self.min_args = len(self.params) if min_args is None else min_args
        self.max_args = len(self.params) if max_args is None else max_args
        self.doc = doc
        self.fn = fn
        self.mutates = mutates


OPS: Dict[str, OpSpec] = {}
# 特殊形式（编译期处理，不走 OPS 调用路径）：var / let / if / and / or / lambda
SPECIAL_FORMS = {
    "var": "读变量：var(\"a.b.c\") 或 var([\"a.b\", 默认值])",
    "let": "局部绑定：{\"let\": {\"bind\": {名字: 表达式}, \"in\": 表达式}}",
    "if": "条件：{\"if\": [条件, 成立值, 否则值]}（三分支写全）",
    "and": "逻辑与（短路）：{\"and\": [e1, e2, ...]}",
    "or": "逻辑或（短路）：{\"or\": [e1, e2, ...]}",
    "lambda": "造函数值：{\"lambda\": {\"params\": [\"x\"], \"body\": 表达式}}",
}


def _op(name, params=(), code=(), min_args=None, max_args=None, doc="",
        mutates=False, variadic=False):
    def deco(fn):
        OPS[name] = OpSpec(name, params, code, min_args, max_args, doc, fn, mutates)
        return fn
    if variadic:
        min_args = 0 if min_args is None else min_args
        max_args = 1 << 30
    return deco


# ── 值工具 ────────────────────────────────────────────────────────
def _seq(v) -> Sequence:
    if v is None:
        return ()
    if isinstance(v, (list, tuple)):
        return v
    if isinstance(v, dict):
        return list(v)
    if isinstance(v, str):
        return v
    return (v,)


def _num(v) -> float:
    if v is None:
        return 0
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0


# 数值算子的类型诊断（ENG-P0-022）。列表/记录/字符串参与 + - * / % 或比大小必须报错，
# 不能静默（QA-LIVE-005 C1 五子棋实案：line.len 用 + 把两个列表拼起来，>= 对列表恒 false，
# 连五永远不判胜却没人报错）。
_CN_TYPE = {"list": "列表", "record": "记录", "string": "字符串"}
_NUM_HINTS = {
    "list": ("数值算子只接数字/null/bool；列表要计数先写 {\"len\": …}"
             "（take_while / filter / map / ray / slice 返回的是列表），要拼接用 concat"),
    "record": ("记录不能参与数值运算：先取字段，如 {\"var\": \"p.side\"} 或 "
               "{\"var\": \"p.position.0\"}"),
    "string": ("字符串不能参与数值运算：拼接用 cat、取长度用 len、"
               "要数字先用 {\"index\": …} 取列表元素"),
}


def _type_tag(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, (list, tuple)):
        return "list"
    if isinstance(v, dict):
        return "record"
    if isinstance(v, str):
        return "string"
    return type(v).__name__


def _num_args(op: str, values) -> List[float]:
    """数值算子的操作数检查：null/bool/number 沿用 _num 口径；list/record/string → LangError。"""
    vals = list(values)
    tags = [_type_tag(v) for v in vals]
    bad = [t for t in tags if t in _CN_TYPE]
    if bad:
        names = "、".join(dict.fromkeys(_CN_TYPE[t] for t in bad))
        raise LangError(
            f"算子 {op!r} 不能作用于{names}（收到 {', '.join(tags)}）：{_NUM_HINTS[bad[0]]}")
    return [_num(v) for v in vals]


def _truthy(v) -> bool:
    if v is None or v is False:
        return False
    if isinstance(v, (list, tuple, dict, str)):
        return len(v) > 0
    return bool(v)


def _hashable(v):
    if isinstance(v, list):
        return tuple(_hashable(x) for x in v)
    if isinstance(v, dict):
        return tuple(sorted((k, _hashable(x)) for k, x in v.items()))
    return v


def _ctx(env: Env):
    """取当前作用域绑定的 state + 它的视图 + rt（Env.st 直接给出 state，免链式查找）。"""
    rt = env.rt
    st = env.st
    if st is None or st is rt.view.state:
        return rt.view.state, rt.view, rt
    v = getattr(st, "view", None)
    if v is None:
        v = rt.view_for(st)
    return st, v, rt


# ── 逻辑 / 比较 / 算术 ────────────────────────────────────────────
@_op("not", ("value",), doc="逻辑非")
def _o_not(env, a):
    return not _truthy(a[0])


@_op("==", ("a", "b"), doc="相等")
def _o_eq(env, a):
    return a[0] == a[1]


@_op("!=", ("a", "b"), doc="不等")
def _o_ne(env, a):
    return a[0] != a[1]


@_op("<", ("a", "b"), doc="小于（只接数值/null/bool；列表/记录/字符串报错，列表先取 len）")
def _o_lt(env, a):
    x, y = _num_args("<", a)
    return x < y


@_op("<=", ("a", "b"), doc="小于等于（只接数值/null/bool；列表/记录/字符串报错，列表先取 len）")
def _o_le(env, a):
    x, y = _num_args("<=", a)
    return x <= y


@_op(">", ("a", "b"), doc="大于（只接数值/null/bool；列表/记录/字符串报错，列表先取 len）")
def _o_gt(env, a):
    x, y = _num_args(">", a)
    return x > y


@_op(">=", ("a", "b"), doc="大于等于（只接数值/null/bool；列表/记录/字符串报错，列表先取 len）")
def _o_ge(env, a):
    x, y = _num_args(">=", a)
    return x >= y


@_op("in", ("x", "collection"), doc="x 是否属于集合（列表/字符串）")
def _o_in(env, a):
    x, seq = a[0], a[1]
    if seq is None:
        return False
    if isinstance(seq, str):
        return x is not None and str(x) in seq
    try:
        return x in seq
    except TypeError:
        return False


@_op("+", ("a", "b", "..."),
      doc="数值相加（只接数值/null/bool）；列表/记录/字符串报错：计数先 {\"len\": …}，"
          "拼接列表用 concat，拼接字符串用 cat",
      variadic=True, min_args=1)
def _o_add(env, a):
    total = 0
    for v in _num_args("+", a):
        total += v
    return total


@_op("-", ("a", "b"), doc="a-b（单参取负）；只接数值/null/bool", min_args=1, max_args=2)
def _o_sub(env, a):
    vals = _num_args("-", a)
    if len(vals) == 1:
        return -vals[0]
    return vals[0] - vals[1]


@_op("*", ("a", "b", "..."), doc="数值相乘（只接数值/null/bool）", variadic=True, min_args=1)
def _o_mul(env, a):
    total = 1
    for v in _num_args("*", a):
        total *= v
    return total


@_op("/", ("a", "b"), doc="a/b（除零得 0；只接数值/null/bool）")
def _o_div(env, a):
    x, b = _num_args("/", a)
    if b == 0:
        return 0
    return x / b


@_op("%", ("a", "b"), doc="取余（除零得 0；只接数值/null/bool）")
def _o_mod(env, a):
    x, b = _num_args("%", a)
    if b == 0:
        return 0
    return x % b


@_op("min", ("a", "b", "..."), doc="最小值（只接数值/null/bool）", variadic=True, min_args=1)
def _o_min(env, a):
    vals = _num_args("min", a)
    return min(vals) if vals else 0


@_op("max", ("a", "b", "..."), doc="最大值（只接数值/null/bool）", variadic=True, min_args=1)
def _o_max(env, a):
    vals = _num_args("max", a)
    return max(vals) if vals else 0


@_op("abs", ("x",), doc="绝对值（只接数值/null/bool）")
def _o_abs(env, a):
    return abs(_num_args("abs", a)[0])


@_op("floor", ("x",), doc="向下取整（只接数值/null/bool）")
def _o_floor(env, a):
    return math.floor(_num_args("floor", a)[0])


# ── 集合 ──────────────────────────────────────────────────────────
def _concat(x, y):
    out = list(_seq(x)) if not isinstance(x, str) else [x]
    out.extend(list(_seq(y)) if not isinstance(y, str) else [y])
    return out


@_op("map", ("list", "expr"), code=("expr",), doc="逐项求值成新列表（it/idx）")
def _o_map(env, a):
    seq, fn = a[0], a[1]
    if not isinstance(fn, Fn):
        return []
    rt = env.rt
    out = []
    for i, it in enumerate(_seq(seq)):
        if i % 32 == 0:
            rt.charge(1)
        out.append(fn.call_it(it, i))
    return out


@_op("filter", ("list", "expr"), code=("expr",), doc="保留谓词为真的项（it/idx）")
def _o_filter(env, a):
    seq, fn = a[0], a[1]
    if not isinstance(fn, Fn):
        return []
    rt = env.rt
    out = []
    for i, it in enumerate(_seq(seq)):
        if i % 32 == 0:
            rt.charge(1)
        if fn.call_it(it, i):
            out.append(it)
    return out


@_op("find", ("list", "expr"), code=("expr",), doc="第一个满足谓词的项，没有则 null")
def _o_find(env, a):
    seq, fn = a[0], a[1]
    if not isinstance(fn, Fn):
        return None
    for i, it in enumerate(_seq(seq)):
        if fn.call_it(it, i):
            return it
    return None


@_op("any", ("list", "expr"), code=("expr",), doc="是否存在满足谓词的项")
def _o_any(env, a):
    seq, fn = a[0], a[1]
    if not isinstance(fn, Fn):
        return False
    rt = env.rt
    for i, it in enumerate(_seq(seq)):
        if i % 32 == 0:
            rt.charge(1)
        if fn.call_it(it, i):
            return True
    return False


@_op("all", ("list", "expr"), code=("expr",), doc="是否全部满足谓词（空列表为真）")
def _o_all(env, a):
    seq, fn = a[0], a[1]
    if not isinstance(fn, Fn):
        return True
    rt = env.rt
    for i, it in enumerate(_seq(seq)):
        if i % 32 == 0:
            rt.charge(1)
        if not fn.call_it(it, i):
            return False
    return True


@_op("count", ("list", "expr"), code=("expr",), doc="满足谓词的项数（省 expr 则为长度）",
     min_args=1, max_args=2)
def _o_count(env, a):
    seq = a[0]
    if len(a) == 1:
        return len(_seq(seq))
    fn = a[1]
    if not isinstance(fn, Fn):
        return 0
    rt = env.rt
    n = 0
    for i, it in enumerate(_seq(seq)):
        if i % 32 == 0:
            rt.charge(1)
        if fn.call_it(it, i):
            n += 1
    return n


@_op("sum", ("list", "expr"), code=("expr",), doc="求和（给 expr 则先逐项求值）",
     min_args=1, max_args=2)
def _o_sum(env, a):
    seq = a[0]
    if len(a) == 1:
        total = 0
        for v in _seq(seq):
            total += _num(v)
        return total
    fn = a[1]
    if not isinstance(fn, Fn):
        return 0
    total = 0
    for i, it in enumerate(_seq(seq)):
        total += _num(fn.call_it(it, i))
    return total


@_op("reduce", ("list", "init", "expr"), code=("expr",),
     doc="折叠：expr 里 acc=累计值、it=当前项、idx=下标")
def _o_reduce(env, a):
    seq, init, fn = a[0], a[1], a[2]
    if not isinstance(fn, Fn):
        return init
    acc = init
    for i, it in enumerate(_seq(seq)):
        acc = fn.call({"acc": acc, "it": it, "idx": i})
    return acc


@_op("range", ("n", "b", "c"), doc="range(n) 或 range(a,b) 或 range(a,b,step)",
     min_args=1, max_args=3)
def _o_range(env, a):
    try:
        if len(a) == 1:
            return list(range(int(_num(a[0]))))
        if len(a) == 2:
            return list(range(int(_num(a[0])), int(_num(a[1]))))
        step = int(_num(a[2])) or 1
        return list(range(int(_num(a[0])), int(_num(a[1])), step))
    except (TypeError, ValueError):
        return []


@_op("concat", ("a", "b", "..."), doc="拼接多个列表", variadic=True, min_args=0)
def _o_concat(env, a):
    out: List[Any] = []
    for v in a:
        if isinstance(v, str):
            out.append(v)
        else:
            out.extend(_seq(v))
    return out


@_op("list", ("a", "b", "..."), variadic=True, min_args=0,
     doc="构造列表字面量：{\"list\": [e1, e2, …]} 按位置求值并返回 [e1, e2, …]（可 0 项，得 []）。"
         "用法要点：在谓词 / 代码实参位置（map/filter/any/all/… 的 expr，def 的 code 形参），"
         "裸数组 [e1, e2] 表示「多个条件全都要成立」（等价 and），不是列表字面量；"
         "要在那里返回数组（如坐标对 [x, y]）必须写 {\"list\": [e1, e2]}。"
         "在普通表达式位置两者等价（推荐统一用 {\"list\": …} 以免位置一变就变味）")
def _o_list(env, a):
    return list(a)


@_op("append", ("list", "item"), doc="列表末尾追加一项（返回新列表）")
def _o_append(env, a):
    out = list(_seq(a[0]))
    out.append(a[1])
    return out


@_op("len", ("x",), doc="长度（列表/字符串/对象；null 为 0）")
def _o_len(env, a):
    x = a[0]
    if x is None:
        return 0
    try:
        return len(x)
    except TypeError:
        return 0


@_op("index", ("list", "i"), doc="取第 i 项（列表负下标；对象按字符串键）；越界/缺键得 null")
def _o_index(env, a):
    target, key = a[0], a[1]
    if isinstance(target, dict):
        return target.get(key) if isinstance(key, str) else None
    seq = _seq(target)
    try:
        i = int(_num(key))
        return seq[i]
    except (IndexError, TypeError, ValueError):
        return None


@_op("keys", ("map",), doc="对象的键列表")
def _o_keys(env, a):
    return list(a[0].keys()) if isinstance(a[0], dict) else []


@_op("values", ("map",), doc="对象的值列表")
def _o_values(env, a):
    return list(a[0].values()) if isinstance(a[0], dict) else []


@_op("slice", ("list", "start", "end"), doc="切片 [start:end]（省 end 到末尾）",
     min_args=2, max_args=3)
def _o_slice(env, a):
    seq = a[0]
    if seq is None:
        return []
    try:
        s = int(_num(a[1]))
        e = int(_num(a[2])) if len(a) > 2 and a[2] is not None else None
        return list(seq[s:e] if e is not None else seq[s:])
    except (TypeError, ValueError):
        return []


@_op("unique", ("list",), doc="去重（保序）")
def _o_unique(env, a):
    seen = set()
    out = []
    for v in _seq(a[0]):
        k = _hashable(v)
        if k in seen:
            continue
        seen.add(k)
        out.append(v)
    return out


@_op("sort", ("list", "key"), code=("key",), doc="排序（给 key 则按 key(it) 排）",
     min_args=1, max_args=2)
def _o_sort(env, a):
    seq = list(_seq(a[0]))
    if len(a) > 1 and isinstance(a[1], Fn):
        fn = a[1]
        try:
            return sorted(seq, key=lambda it: _num(fn.call_it(it)))
        except TypeError:
            return seq
    try:
        return sorted(seq, key=lambda v: (_hashable(v) if not isinstance(v, (int, float)) else v))
    except TypeError:
        return seq


@_op("flatten", ("list",), doc="摊平一层嵌套列表")
def _o_flatten(env, a):
    out = []
    for v in _seq(a[0]):
        if isinstance(v, (list, tuple)):
            out.extend(v)
        else:
            out.append(v)
    return out


@_op("take_while", ("list", "expr"), code=("expr",), doc="从头取到谓词首次为假")
def _o_take_while(env, a):
    seq, fn = a[0], a[1]
    if not isinstance(fn, Fn):
        return []
    out = []
    for i, it in enumerate(_seq(seq)):
        if not fn.call_it(it, i):
            break
        out.append(it)
    return out


@_op("drop_while", ("list", "expr"), code=("expr",), doc="丢掉开头谓词为真的项")
def _o_drop_while(env, a):
    seq, fn = a[0], a[1]
    items = list(_seq(seq))
    if not isinstance(fn, Fn):
        return items
    for i, it in enumerate(items):
        if not fn.call_it(it, i):
            return items[i:]
    return []


@_op("index_of", ("list", "expr"), code=("expr",), doc="首个满足谓词的下标，没有则 -1")
def _o_index_of(env, a):
    seq, fn = a[0], a[1]
    if not isinstance(fn, Fn):
        return -1
    for i, it in enumerate(_seq(seq)):
        if fn.call_it(it, i):
            return i
    return -1


# ── 字符串 ────────────────────────────────────────────────────────
@_op("cat", ("a", "b", "..."), doc="字符串拼接", variadic=True, min_args=0)
def _o_cat(env, a):
    return "".join("" if v is None else str(v) for v in a)


@_op("split", ("text", "sep"), doc="按分隔符切分字符串")
def _o_split(env, a):
    text = "" if a[0] is None else str(a[0])
    sep = "" if a[1] is None else str(a[1])
    if not sep:
        return list(text)
    return text.split(sep)


@_op("contains", ("collection", "item"), doc="字符串/列表是否含有某元素")
def _o_contains(env, a):
    col, item = a[0], a[1]
    if col is None:
        return False
    if isinstance(col, str):
        return item is not None and str(item) in col
    try:
        return item in col
    except TypeError:
        return False


# ── 棋盘几何 ──────────────────────────────────────────────────────
@_op("piece_at", ("pos",), doc="该格上的存活棋子（没有则 null）")
def _o_piece_at(env, a):
    _st, view, _rt = _ctx(env)
    return view.piece_at(a[0])


@_op("in_bounds", ("pos",), doc="坐标是否在棋盘内")
def _o_in_bounds(env, a):
    _st, view, _rt = _ctx(env)
    return view.in_bounds(a[0])


@_op("region", ("name", "side"), doc="命名区域的格子列表（省 side 用当前 side）",
     min_args=1, max_args=2)
def _o_region(env, a):
    _st, view, _rt = _ctx(env)
    side = a[1] if len(a) > 1 and a[1] is not None else lookup(env, "side")
    return view.region_cells(a[0], side)


@_op("in_region", ("pos", "name", "side"), doc="坐标是否在命名区域内",
     min_args=2, max_args=3)
def _o_in_region(env, a):
    pos, name = a[0], a[1]
    if not isinstance(pos, (list, tuple)) or len(pos) != 2:
        return False
    _st, view, _rt = _ctx(env)
    side = a[2] if len(a) > 2 and a[2] is not None else lookup(env, "side")
    try:
        return (int(pos[0]), int(pos[1])) in view.board.region_set(name, side)
    except (TypeError, ValueError):
        return False


@_op("neighbors", ("pos", "mode"), doc="相邻格（mode: orth[默认]/diag/all）",
     min_args=1, max_args=2)
def _o_neighbors(env, a):
    _st, view, _rt = _ctx(env)
    mode = a[1] if len(a) > 1 and a[1] is not None else "orth"
    return view.neighbors(a[0], str(mode))


@_op("ray", ("pos", "dir", "max", "pass"),
     doc="沿方向依次经过的格子（从 pos 的下一格起，不含 pos 本身）：默认含首个被占格并随停；"
         "pass=true 时穿透棋子，返回整条射线（只受边界与 max 限制；max 省略/负数=不限）",
     min_args=2, max_args=4)
def _o_ray(env, a):
    _st, view, rt = _ctx(env)
    rt.charge(1)
    return view.ray(a[0], a[1],
                    a[2] if len(a) > 2 else None,
                    bool(a[3]) if len(a) > 3 else False)


@_op("sym_expand", ("to", "block", "sym"),
     doc="把方向向量+阻挡偏移按对称群展开（none/rotate4/rotate4_mirror/rotate8/mirror_x/mirror_y/mirror）",
     min_args=2, max_args=3)
def _o_sym_expand(env, a):
    to = a[0]
    if len(a) == 3:
        block, sym = a[1], a[2]
    elif len(a) == 2 and isinstance(a[1], str) and a[1] in ("none", "rotate4", "rotate4_mirror",
                                                            "rotate8", "mirror_x", "mirror_y", "mirror"):
        block, sym = None, a[1]
    else:
        block, sym = a[1], "none"
    if not isinstance(to, (list, tuple)) or len(to) != 2:
        return []
    try:
        return sym_expand(to, block, str(sym or "none"))
    except ValueError as e:
        raise LangError(str(e))


# ── 规则 / 状态（读）───────────────────────────────────────────────
@_op("legal_moves", ("piece",), doc="该棋子的候选目标格（按它类型定义的 moves 求值，不含合法性过滤）")
def _o_legal_moves(env, a):
    piece = a[0]
    if not isinstance(piece, dict):
        return []
    rt = env.rt
    if rt.engine is None:
        return []
    rt.charge(1)
    return rt.engine.raw_targets(piece, env)


@_op("legal_actions", ("side",), doc="该方全部合法动作（含 turn.legal 合法性过滤）；记录形如 {type,piece_id,to,...}",
     min_args=0, max_args=1)
def _o_legal_actions(env, a):
    rt = env.rt
    if rt.engine is None:
        return []
    side = a[0] if a and a[0] is not None else lookup(env, "side")
    rt.charge(4)
    return rt.engine.legal_actions_env(side, env)


@_op("candidate_actions", ("side",),
     doc="该方的候选动作（走法/落点合法但不过 turn.legal 过滤）——写将死/困毙/自检判断时用",
     min_args=0, max_args=1)
def _o_candidate_actions(env, a):
    rt = env.rt
    if rt.engine is None:
        return []
    side = a[0] if a and a[0] is not None else lookup(env, "side")
    rt.charge(4)
    return rt.engine.candidate_actions_env(side, env)


@_op("can_act", ("side",), doc="该方是否还有合法动作",
     min_args=0, max_args=1)
def _o_can_act(env, a):
    rt = env.rt
    if rt.engine is None:
        return False
    side = a[0] if a and a[0] is not None else lookup(env, "side")
    rt.charge(4)
    return rt.engine.can_act_env(side, env)


@_op("simulate", ("action", "expr"), code=("expr",),
     doc="走完该动作之后的棋盘投影：只给 action 返回状态，再给 expr 则在那状态上求值（纯读）",
     min_args=1, max_args=2)
def _o_simulate(env, a):
    action = a[0]
    rt = env.rt
    if rt.engine is None:
        raise LangError("simulate 需要引擎上下文")
    rt.charge(1)
    st, view, _rt = _ctx(env)
    if len(a) == 1:
        return rt.engine.simulate_state(st, view, action)
    fn = a[1]
    if not isinstance(fn, Fn):
        return None
    return rt.engine.simulate_eval(st, view, action, fn)


@_op("random", ("n",), doc="0..n-1 的随机整数（随局面定种子：同一局面结果一致）")
def _o_random(env, a):
    rt = env.rt
    rnd = rt.rnd()
    try:
        n = int(_num(a[0]))
    except (TypeError, ValueError):
        return 0
    if n <= 0:
        return 0
    return rnd.randrange(n)


# ── 函数值 ────────────────────────────────────────────────────────
@_op("apply", ("fn", "bindings"), doc="用给定绑定调用函数值（bindings 是 {名字: 值} 记录）",
     min_args=1, max_args=2)
def _o_apply(env, a):
    fn = a[0]
    if not isinstance(fn, Fn):
        return None
    bindings = a[1] if len(a) > 1 and isinstance(a[1], dict) else {}
    return fn.call(bindings)


# ── 状态写入（只允许出现在 effects 的 do 列表里）────────────────────
def _target_pieces(state, value) -> List[dict]:
    """把「棋子 / 棋子 id / 棋子列表」统一成棋子列表。"""
    out: List[dict] = []
    if value is None:
        return out
    if isinstance(value, dict):
        pid = value.get("id")
        if pid is not None:
            for p in state.get("pieces") or ():
                if p.get("id") == pid:
                    return [p]
            return []
        return [value] if "position" in value else []
    if isinstance(value, str):
        for p in state.get("pieces") or ():
            if p.get("id") == value:
                return [p]
        return []
    if isinstance(value, (list, tuple)):
        for item in value:
            out.extend(_target_pieces(state, item))
        return out
    return out


def _other_side(rt, side):
    sides = rt.sides or ("red", "black")
    if side in sides:
        return sides[(sides.index(side) + 1) % len(sides)]
    return sides[0] if sides else "black"


_MUT_DOC = "（状态写入，仅 effects.do 可用）"


@_op("set_piece", ("fields",), doc="改棋子字段：" + _MUT_DOC + "{id|piece, ...要改的字段}", mutates=True)
def _o_set_piece(env, a):
    st, view, rt = _ctx(env)
    rec = a[0]
    if not isinstance(rec, dict):
        return False
    pid = rec.get("id")
    targets = _target_pieces(st, rec.get("piece") if "piece" in rec else pid)
    fields = {k: v for k, v in rec.items() if k not in ("id", "piece")}
    for p in targets:
        if rt.journal is not None:
            rt.journal.piece(p)
        p.update(fields)
    view.rebuild()
    return True


@_op("spawn", ("spec",), doc="新增棋子：" + _MUT_DOC + "{type, pos, side?, name?}", mutates=True)
def _o_spawn(env, a):
    st, view, rt = _ctx(env)
    rec = a[0] if isinstance(a[0], dict) else {}
    ptype = rec.get("type")
    pos = rec.get("pos") or rec.get("position")
    if ptype is None or not isinstance(pos, (list, tuple)) or len(pos) != 2:
        return False
    side = rec.get("side") or lookup(env, "side")
    pdef = rt.engine.rules.pieces.get(ptype) if rt.engine is not None else None
    if pdef is None:
        return False
    n = sum(1 for q in (st.get("pieces") or ()) if q.get("side") == side) + 1
    attrs = dict(pdef.attrs)
    attrs["value"] = pdef.value
    attrs.update(rec.get("attrs") or {})
    piece = {
        "id": rec.get("id") or f"{side}_{ptype}_{n}",
        "type": ptype,
        "name": rec.get("name") or rt.engine.name_for(ptype, side),
        "side": side,
        "position": [int(pos[0]), int(pos[1])],
        "is_alive": True,
        "custom_properties": {},
        "attrs": attrs,
    }
    if rt.journal is not None:
        rt.journal.spawn(st)
    st.setdefault("pieces", []).append(piece)
    view.rebuild()
    return piece


@_op("kill", ("piece",), doc="移出战场（is_alive=false）：" + _MUT_DOC + "棋子或棋子列表", mutates=True)
def _o_kill(env, a):
    st, view, rt = _ctx(env)
    targets = _target_pieces(st, a[0])
    for p in targets:
        if rt.journal is not None:
            rt.journal.piece(p)
        p["is_alive"] = False
    if targets:
        view.rebuild()
    return bool(targets)


@_op("flip", ("piece",), doc="翻转归方（换边）：" + _MUT_DOC + "棋子或棋子列表", mutates=True)
def _o_flip(env, a):
    st, view, rt = _ctx(env)
    targets = _target_pieces(st, a[0])
    for p in targets:
        if rt.journal is not None:
            rt.journal.piece(p)
        p["side"] = _other_side(rt, p.get("side"))
    if targets:
        view.rebuild()
    return bool(targets)


@_op("move_piece", ("piece", "to"), doc="把棋子挪到某格：" + _MUT_DOC, mutates=True)
def _o_move_piece(env, a):
    st, view, rt = _ctx(env)
    targets = _target_pieces(st, a[0])
    to = a[1]
    if not isinstance(to, (list, tuple)) or len(to) != 2:
        return False
    for p in targets:
        if rt.journal is not None:
            rt.journal.piece(p)
        p["position"] = [int(to[0]), int(to[1])]
    if targets:
        view.rebuild()
    return bool(targets)


@_op("set_var", ("spec",), doc="写状态变量：" + _MUT_DOC + "{name, op: '='|'+='|'-='|'*=', value}",
     mutates=True)
def _o_set_var(env, a):
    st, _view, rt = _ctx(env)
    rec = a[0] if isinstance(a[0], dict) else {}
    name = rec.get("name")
    if name is None:
        return False
    name = str(name)
    variables = st.setdefault("variables", {})
    cur = variables.get(name, 0)
    op = rec.get("op") or "="
    value = rec.get("value")
    try:
        if op == "+=":
            new = _num(cur) + _num(value)
        elif op == "-=":
            new = _num(cur) - _num(value)
        elif op == "*=":
            new = _num(cur) * _num(value)
        else:
            new = value
    except (TypeError, ValueError):
        new = value
    if rt.journal is not None:
        rt.journal.var(st, name, cur)
    variables[name] = new
    return True


@_op("add_ap", ("spec",), doc="增减行动点预算：" + _MUT_DOC + "{side?, count}", mutates=True)
def _o_add_ap(env, a):
    st, _view, rt = _ctx(env)
    rec = a[0] if isinstance(a[0], dict) else {}
    count = rec.get("count", 1)
    side = rec.get("side") or st.get("current_turn")
    ts = st.get("turn_steps")
    if not isinstance(ts, dict) or ts.get("side") != side:
        if rt.journal is not None:
            rt.journal.scalar(st, "turn_steps")
        ts = {"side": side, "allowed": 0, "used": 0}
        st["turn_steps"] = ts
    if rt.journal is not None:
        rt.journal.scalar(st, "turn_steps")
    try:
        ts["allowed"] = int(ts.get("allowed", 0)) + int(_num(count))
    except (TypeError, ValueError):
        pass
    return True


@_op("emit", ("event",), doc="触发事件（走 effects 的 on 匹配）：" + _MUT_DOC, mutates=True)
def _o_emit(env, a):
    st, view, rt = _ctx(env)
    event = a[0]
    if not isinstance(event, str) or rt.engine is None:
        return False
    rt.charge(2)
    # run_effects(event, rt, state, bind=None)：事件按名字派发，绑定沿用调用点的 side/actor
    side = None
    try:
        side = lookup(env, "side")
    except Exception:
        side = None
    bind = None
    if isinstance(side, str):
        bind = {"side": side, "actor": side, "opponent": lookup(env, "opponent")}
    rt.engine.run_effects(event, rt, st, bind)
    return True


@_op("for_each", ("list", "expr"), code=("expr",), doc="遍历执行（it/idx）；effects 里做批量写入",
     mutates=True)
def _o_for_each(env, a):
    seq, fn = a[0], a[1]
    if not isinstance(fn, Fn):
        return False
    for i, it in enumerate(_seq(seq)):
        fn.call_it(it, i)
    return True


# ── 供 list_primitives 使用的清单 ──────────────────────────────────
def kernel_docs() -> Dict[str, Dict[str, Any]]:
    """内核算子清单（名字 / 参数 / 说明 / 是否写状态）。"""
    out: Dict[str, Dict[str, Any]] = {}
    for name, spec in OPS.items():
        args = list(spec.params)
        if spec.code:
            args = [a + "*" if a in spec.code else a for a in args]
        out[name] = {"args": args, "doc": spec.doc,
                     "mutates": spec.mutates}
    for name, doc in SPECIAL_FORMS.items():
        out[name] = {"args": [], "doc": doc, "mutates": False, "form": True}
    return out


__all__ = ["OPS", "OpSpec", "SPECIAL_FORMS", "kernel_docs"]
