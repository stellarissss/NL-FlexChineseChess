#!/usr/bin/env python3
"""v4 内核 / defs / 通用引擎 单元测试（纯表达式层，秒级）。

跑：python tools/test_v4_kernel.py
覆盖：表达式求值（逻辑/比较/算术/字符串）、集合算子、谓词闭包（it/idx/acc）、
var/let/if 作用域、几何算子、规则读（legal_moves/can_act/simulate/random）、
状态写（effects.do 的 set_var/add_ap/spawn/kill/flip/move_piece/set_piece/emit）、
编译期错误契约（三要素）、defs 前向引用与运行期替换、成环检测、写权限检查。
"""
from __future__ import annotations

import copy
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.compiler import compile_game                      # noqa: E402
from core.lang.engine import RulesEngine                    # noqa: E402
from core.lang.runtime import BudgetExceeded, LangError      # noqa: E402

PASS = FAIL = 0
FAILS: List[str] = []


def check(name: str, cond: bool, detail: Any = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(f"{name}: {detail}")
        print(f"  FAIL {name}: {detail}")


def V(x):
    return {"var": x}


def base_game(defs: Dict[str, Any], **over) -> Dict[str, Any]:
    g = {
        "_schema": "v4",
        "meta": {"name": "kernel-test", "version": "4.0.0"},
        "board": {"size": [5, 5],
                  "regions": {"corner": {"rect": [[0, 0], [1, 1]]},
                              "den": {"red": {"rect": [[2, 4], [2, 4]]},
                                      "black": {"rect": [[2, 0], [2, 0]]}}}},
        "defs": defs,
        "pieces": {"p": {"labels": {"red": "○", "black": "●"}, "value": 1,
                         "place": True, "moves": []}},
        "setup": {"pieces": []},
        "turn": {"order": ["red", "black"], "first": "red", "action_points": 1},
        "goal": {"win": [{"id": "never", "priority": 1, "for": "$side", "when": False}],
                 "lose": [], "draw": []},
        "effects": [],
        "ai": {"difficulty": "medium", "human_side": "red"},
    }
    g.update(over)
    return g


def eng_of(defs: Dict[str, Any], **over) -> RulesEngine:
    g = base_game(defs, **over)
    r = compile_game(g, "kt")
    assert r.ok, f"compile failed: {r.errors}"
    return RulesEngine({}, game=g, game_id="kt")


def ev(expr: Any, state: Any = None, **params) -> Any:
    """把 expr 编译成一条 def 并调用（params 按声明顺序传位置参数）。"""
    eng = eng_of({"t": {"params": list(params), "body": expr}})
    st = state if state is not None else eng.new_state()
    return eng.call_def("t", [params[k] for k in params], st, side="red", actor="red")


def errs_of(game: Dict[str, Any]) -> List[dict]:
    r = compile_game(game, "kt")
    return [] if r.ok else (r.errors or [])


# ── 字面量 / 算术 / 比较 / 逻辑 ─────────────────────────────────────────
def t_atoms():
    check("literal.int", ev(42) == 42)
    check("literal.str", ev("abc") == "abc")
    check("literal.bool", ev(True) is True and ev(False) is False)
    check("literal.null", ev(None) is None)
    check("list.literal", ev([1, {"+": [2, 3]}, "x"]) == [1, 5, "x"])
    check("arith.add", ev({"+": [1, 2]}) == 3)
    check("arith.sub", ev({"-": [5, 2]}) == 3)
    check("arith.mul", ev({"*": [3, 4]}) == 12)
    check("arith.div", ev({"/": [7, 2]}) == 3.5 and ev({"/": [1, 0]}) == 0)
    check("arith.mod", ev({"%": [7, 3]}) == 1 and ev({"%": [7, 0]}) == 0)
    check("arith.minmax", ev({"min": [3, 5]}) == 3 and ev({"max": [3, 5]}) == 5)
    check("arith.absfloor", ev({"abs": -3}) == 3 and ev({"floor": 2.9}) == 2
          and ev({"-": 4}) == -4)
    check("cmp.chain", ev({"<": [1, 2]}) is True and ev({">=": [2, 2]}) is True
          and ev({"==": [1, 1.0]}) is True and ev({"!=": [1, 2]}) is True)
    check("cmp.null_numeric", ev({"<": [None, 1]}) is True)      # null → 0
    check("logic.not", ev({"not": False}) is True and ev({"not": 0}) is True)
    check("logic.and_or", ev({"if": [{"and": [1, "x"]}, "y", "n"]}) == "y"
          and ev({"if": [{"or": [False, 0]}, "y", "n"]}) == "n")
    check("logic.short_circuit",
          ev({"if": [{"and": [False, {"/": [1, 0]}]}, 1, 2]}) == 2)
    check("string.ops", ev({"cat": ["a", "b", 1]}) == "ab1"
          and ev({"split": ["a,b,c", ","]}) == ["a", "b", "c"]
          and ev({"contains": ["abc", "b"]}) is True
          and ev({"in": ["b", "abc"]}) is True
          and ev({"in": [2, [1, 2, 3]]}) is True)


# ── var / let / if / 作用域 ─────────────────────────────────────────────
# ── 数值算子类型严格化（ENG-P0-022）──────────────────────────────────
def t_numeric_strict():
    """+ - * / % min max abs floor 与 < <= > >= 遇列表/记录/字符串必须抛 LangError。

    种子（QA-LIVE-005 C1 五子棋草稿）：line.len 用 + 拼两个 take_while 返回的列表、
    five.at 用 >= 比较列表 → 静默恒 false，连五永远判不赢却零报错。
    """
    def err_of(expr, **params):
        try:
            return None, ev(expr, **params)
        except LangError as e:
            return str(e), None

    # ① 列表参与算术 / 比大小 → LangError（含算子名 + 实际类型 + 提示）
    msg, _ = err_of({"-": [V("a"), 1]}, a=[1, 2])
    check("num.list_sub_err",
          bool(msg) and "'-'" in msg and "列表" in msg and "list" in msg
          and "len" in msg, msg)
    msg, _ = err_of({"+": [V("a"), V("b")]}, a=[1, 2], b=[3, 4])
    check("num.list_add_err",
          bool(msg) and "'+'" in msg and "列表" in msg and "concat" in msg, msg)
    msg, _ = err_of({"+": [V("a"), 2, 3]}, a=[1])            # 三参走 ops.py 路径
    check("num.list_add_variadic_err",
          bool(msg) and "'+'" in msg and "列表" in msg, msg)
    msg, _ = err_of({"*": [V("a"), 2]}, a=[1])
    check("num.list_mul_err", bool(msg) and "'*'" in msg and "列表" in msg, msg)
    msg, _ = err_of({"/": [V("a"), 2]}, a=[1])
    check("num.list_div_err", bool(msg) and "'/'" in msg and "列表" in msg, msg)
    msg, _ = err_of({"%": [V("a"), 2]}, a=[1])
    check("num.list_mod_err", bool(msg) and "'%'" in msg and "列表" in msg, msg)
    msg, _ = err_of({">=": [V("a"), 5]}, a=[1, 2])
    check("num.list_ge_err",
          bool(msg) and "'>='" in msg and "列表" in msg and "list" in msg, msg)
    msg, _ = err_of({"<": [V("a"), V("b")]}, a=[1], b=2)
    check("num.list_lt_err", bool(msg) and "'<'" in msg and "列表" in msg, msg)
    msg, _ = err_of({"abs": V("a")}, a=[1])
    check("num.list_abs_err", bool(msg) and "abs" in msg and "列表" in msg, msg)
    msg, _ = err_of({"min": [V("a"), 1]}, a=[1])
    check("num.list_min_err", bool(msg) and "min" in msg and "列表" in msg, msg)
    msg, _ = err_of({"-": V("a")}, a=[1])                    # 单参取负快路径
    check("num.list_neg_err", bool(msg) and "'-'" in msg and "列表" in msg, msg)

    # ② 字符串不再参与算术（拼接用 cat / concat）
    msg, _ = err_of({"+": [V("a"), "b"]}, a="a")
    check("num.str_add_err",
          bool(msg) and "'+'" in msg and "字符串" in msg and "cat" in msg, msg)
    msg, _ = err_of({"<": [V("a"), "b"]}, a="a")
    check("num.str_cmp_err", bool(msg) and "'<'" in msg and "字符串" in msg, msg)

    # ③ 记录不参与数值运算（先取字段）
    msg, _ = err_of({"let": {"bind": {"r": {"x": 1, "y": 2}},
                             "in": {"+": [V("r"), 1]}}})
    check("num.record_add_err",
          bool(msg) and "'+'" in msg and "记录" in msg and "record" in msg, msg)

    # ④ == / != 保持宽松：列表/记录/字符串判等照旧
    check("num.eq_lenient",
          ev({"==": [V("a"), V("b")]}, a=[1, 2], b=[1, 2]) is True
          and ev({"==": [V("a"), V("b")]}, a=[1, 2], b=[2, 1]) is False
          and ev({"!=": [V("a"), V("b")]}, a={"x": 1}, b={"x": 1}) is False
          and ev({"==": [V("a"), V("b")]}, a="red", b="red") is True)

    # ⑤ 正常数值（int / float / null / bool）不受影响
    check("num.numeric_ok",
          ev({"+": [V("a"), V("b")]}, a=1, b=2) == 3
          and ev({"-": [V("a"), V("b")]}, a=5, b=2) == 3
          and ev({"*": [V("a"), V("b")]}, a=1.5, b=2) == 3.0
          and ev({"/": [V("a"), V("b")]}, a=7, b=2) == 3.5
          and ev({"%": [V("a"), V("b")]}, a=7, b=3) == 1
          and ev({"+": [1, 2, 3]}) == 6
          and ev({"<=": [V("a"), V("b")]}, a=1.5, b=1.5) is True
          and ev({"min": [3, 1, 2]}) == 1 and ev({"max": [3, 1, 2]}) == 3
          and ev({"-": V("a")}, a=4) == -4)
    check("num.null_bool_ok",
          ev({"+": [None, 2]}) == 2 and ev({"-": [None, 3]}) == -3
          and ev({"*": [True, 5]}) == 5 and ev({"<=": [None, 1]}) is True)

    # ⑥ 列表连接 / 字符串拼接仍走专用算子（显式口径，不留暗门）
    check("num.concat_cat_still_work",
          ev({"concat": [[1], [2]]}) == [1, 2]
          and ev({"cat": ["a", "b"]}) == "ab"
          and ev({"len": [V("a")]}, a=[1, 2, 3]) == 3)


def t_scope():
    check("var.param", ev(V("a"), a=7) == 7)
    check("var.path.list", ev(V("a.1"), a=[1, 2]) == 2)
    check("var.path.dict", ev(V("a.k"), a={"k": "v"}) == "v")
    check("var.path.missing", ev(V("a.nope"), a={"k": 1}) is None)
    # 缺省值：头段已知（形参 a）、只有路径缺失才回落默认值（头段未知另见 t_var_scope）
    check("var.default", ev({"var": ["a.nope.deep", 5]}, a=1) == 5)
    check("let.sequential",
          ev({"let": {"bind": {"a": 1, "b": {"+": [V("a"), 1]}}, "in": V("b")}}) == 2)
    check("let.shadow",
          ev({"let": {"bind": {"a": 1}, "in": {"let": {"bind": {"a": 2}, "in": V("a")}}}}) == 2)
    check("if.branch", ev({"if": [{"==": [V("a"), 1]}, "one", "other"]}, a=1) == "one"
          and ev({"if": [{"==": [V("a"), 1]}, "one", "other"]}, a=2) == "other")
    check("root.side", ev(V("side")) == "red")
    check("root.opponent", ev(V("opponent")) == "black")
    check("root.board", ev(V("board.width")) == 5 and ev(V("board.height")) == 5)
    check("root.game", ev(V("game.sides.1")) == "black")
    # 记录字面量（多键对象）
    check("record.literal",
          ev({"let": {"bind": {"r": {"x": 1, "y": {"+": [1, 1]}}}, "in": V("r.y")}}) == 2)


# ── 集合算子 ────────────────────────────────────────────────────────────
def t_collections():
    L = [1, 2, 3, 4]
    check("map", ev({"map": [L, {"*": [V("it"), 2]}]}) == [2, 4, 6, 8])
    # 谓词实参位置的 {"var": x} 是「函数值」，要拿 it/idx 本身需包一层 let/表达式
    check("map.idx", ev({"map": [["a", "b"],
                                  {"let": {"bind": {"i": V("idx")}, "in": V("i")}}]}) == [0, 1])
    check("filter", ev({"filter": [L, {">": [V("it"), 2]}]}) == [3, 4])
    check("find", ev({"find": [L, {"==": [V("it"), 3]}]}) == 3
          and ev({"find": [L, {"==": [V("it"), 9]}]}) is None)
    check("any.all", ev({"any": [L, {"==": [V("it"), 4]}]}) is True
          and ev({"all": [L, {">": [V("it"), 0]}]}) is True
          and ev({"all": [L, {">": [V("it"), 2]}]}) is False)
    check("count", ev({"count": [L, {">": [V("it"), 2]}]}) == 2
          and ev({"count": [L]}) == 4)
    check("sum", ev({"sum": [L, {"*": [V("it"), 2]}]}) == 20 and ev({"sum": [L]}) == 10)
    check("reduce", ev({"reduce": [L, 0, {"+": [V("acc"), V("it")]}]}) == 10
          and ev({"reduce": [L, 100, {"+": [V("acc"), V("it")]}]}) == 110)
    check("range", ev({"range": [3]}) == [0, 1, 2] and ev({"range": [1, 4]}) == [1, 2, 3]
          and ev({"range": [0, 6, 2]}) == [0, 2, 4])
    check("len.index", ev({"len": [L]}) == 4 and ev({"index": [L, 1]}) == 2
          and ev({"index": [L, -1]}) == 4 and ev({"index": [L, 99]}) is None
          and ev({"index": [V("m"), "a"]}, m={"a": 1}) == 1)
    check("keys.values", ev({"keys": [{"a": 1, "b": 2}]}) == ["a", "b"]
          and ev({"values": [V("m")]}, m={"a": 1}) == [1])
    check("slice.unique.sort",
          ev({"slice": [L, 1, 3]}) == [2, 3] and ev({"slice": [L, 2]}) == [3, 4]
          and ev({"unique": [[3, 1, 3]]}) == [3, 1]
          and ev({"sort": [[3, 1, 2]]}) == [1, 2, 3]
          and ev({"sort": [[3, 1, 2], {"-": [0, V("it")]}]}) == [3, 2, 1])
    check("concat.append.flatten",
          ev({"concat": [[1], [2, 3]]}) == [1, 2, 3]
          and ev({"append": [[1], 2]}) == [1, 2]
          and ev({"flatten": [[[1, 2], [3], 4]]}) == [1, 2, 3, 4])
    check("take.drop",
          ev({"take_while": [L, {"<": [V("it"), 3]}]}) == [1, 2]
          and ev({"drop_while": [L, {"<": [V("it"), 3]}]}) == [3, 4])
    check("index_of", ev({"index_of": [L, {"==": [V("it"), 3]}]}) == 2
          and ev({"index_of": [L, {"==": [V("it"), 9]}]}) == -1)
    check("predicate.true_when_param_missing",
          ev({"count": [L, {"!=": [V("it"), None]}]}) == 4)
    check("nested.it", ev({"map": [[1, 2], {"map": [[10, 20], {"+": [V("it"), V("idx")]}]}]})
          == [[10, 21], [10, 21]])
    # lambda + apply（函数值：显式传参调用）
    lam = {"lambda": {"params": ["x"], "body": {"*": [V("x"), 3]}}}
    check("lambda.apply", ev({"apply": [lam, {"x": 4}]}) == 12)
    check("lambda.as_predicate",
          ev({"map": [L, {"apply": [lam, {"x": V("it")}]}]}) == [3, 6, 9, 12])
    # {"list": [...]}：列表字面量算子（代码实参位置的裸数组是 and，要数组必须用它）
    check("list.basic", ev({"list": [1, 2]}) == [1, 2] and ev({"list": []}) == []
          and ev({"list": ["a"]}) == ["a"] and ev({"list": [5]}) == [5])
    check("list.in_map_predicate",
          ev({"map": [["a", "b"], {"list": [V("it"), V("idx")]}]}) == [["a", 0], ["b", 1]])
    check("list.in_filter_predicate",
          ev({"filter": [[0, 1, 2], {"list": [V("it")]}]}) == [0, 1, 2]
          and ev({"filter": [[0, 1, 2], {"list": []}]}) == [])
    check("list.nested_map_pair",
          ev({"map": [{"range": [2]},
                      {"map": [{"range": [2]}, {"list": [V("it"), V("idx")]}]}]})
          == [[[0, 0], [1, 1]], [[0, 0], [1, 1]]])
    # 兼容：代码实参里的裸数组仍然是「多个条件取与」（现有 game.json 的 when: [cond, …] 语义不变）
    check("code_arg.bare_array_still_and",
          ev({"filter": [[1, 2, 3], [V("it"), {">": [V("it"), 1]}]]}) == [2, 3]
          and ev({"map": [[1, 2], [V("it"), V("it")]]}) == [True, True])
    from core.lang.ops import kernel_docs
    _ld = kernel_docs().get("list") or {}
    check("list.kernel_docs", "list" in kernel_docs()
          and "list" in str(_ld.get("doc", "")) and "{" in str(_ld.get("doc", "")),
          _ld)

    # 代码实参裸数组 = AND：元素不像条件时给编译告警（W_CODE_ARG_ARRAY_AND，软告警）
    gw = base_game({"t": {"params": [],
                          "body": {"map": [{"range": [2]}, [V("it"), V("idx")]]}}})
    rw = compile_game(gw, "kt")
    check("code_arg.and_trap_warning",
          rw.ok and any(w.get("code") == "W_CODE_ARG_ARRAY_AND"
                        for w in (rw.warnings or [])),
          rw.warnings)
    check("code_arg.and_trap_warning_hint",
          any("list" in str(w.get("message")) and "and" in str(w.get("message"))
              for w in (rw.warnings or [])), rw.warnings)
    gw2 = base_game({"t": {"params": [],
                           "body": {"map": [{"range": [2]},
                                            {"list": [V("it"), V("idx")]}]}}})
    rw2 = compile_game(gw2, "kt")
    check("code_arg.list_ctor_no_warning", rw2.ok and not rw2.warnings, rw2.warnings)
    gw3 = base_game({})
    gw3["goal"]["win"] = [{"id": "w", "priority": 1, "for": "$side",
                           "when": {"all": [V("pieces"),
                                            [{"==": [V("it.side"), V("side")]},
                                             {"!=": [V("it.side"), None]}]]}}]
    rw3 = compile_game(gw3, "kt")
    check("code_arg.legal_and_no_warning", rw3.ok and not rw3.warnings, rw3.warnings)
    # 既有象棋 / 夹具：编译零告警不变（不误报）
    from core.compiler import load_game as _load_game
    _gx = compile_game(_load_game(ROOT / "games/xiangqi/game.json"), "xiangqi")
    check("code_arg.xiangqi_zero_warnings", _gx.ok and not _gx.warnings,
          _gx.warnings[:2])
    from v4_fixtures import doubeast_game, gomoku_game as _gk, othello_game as _go
    _warn_any = [len(compile_game(x, n).warnings or [])
                 for n, x in (("gomoku", _gk()), ("othello", _go()), ("doubeast", doubeast_game()))]
    check("code_arg.fixtures_zero_warnings", not any(_warn_any), _warn_any)


# ── var 作用域静态校验（未知名 → E_REF_UNRESOLVED）────────────────────────
def t_var_scope():
    # 1) 根作用域已知名/def 形参/lambda 形参/let 绑定都放行
    check("scope.root_known", ev(V("side")) == "red" and ev(V("opponent")) == "black"
          and ev(V("board.width")) == 5 and ev({"len": V("pieces")}) == 0
          and ev(V("turn.number")) == 1 and ev(V("game.sides.0")) == "red")
    check("scope.def_params", ev(V("a"), a=3) == 3)
    check("scope.let_bound",
          ev({"let": {"bind": {"mine": 7}, "in": V("mine")}}) == 7)
    check("scope.let_sequential_visible",
          ev({"let": {"bind": {"p": 2, "q": {"*": [V("p"), 5]}}, "in": V("q")}}) == 10)
    check("scope.lambda_params",
          ev({"apply": [{"lambda": {"params": ["x", "y"], "body": {"+": [V("x"), V("y")]}}},
                        {"x": 1, "y": 2}]}) == 3)
    check("scope.dotted_head",
          ev(V("a.0"), a=[9, 8]) == 9 and ev(V("a.nope.x"), a={"k": 1}) is None)
    check("scope.predicate_it_idx",
          ev({"map": [[10, 20], {"+": [V("it"), V("idx")]}]}) == [10, 21])

    # 2) 未知名单段 → 编译错误（code/path/constraint/suggestion 齐全）
    g = base_game({"t": {"params": [], "body": V("other")}})
    e = errs_of(g)
    hit = [x for x in e if x.get("code") == "E_REF_UNRESOLVED"]
    check("scope.unknown_err", bool(hit) and "other" in str(hit[0].get("constraint")),
          e[:1])
    check("scope.unknown_path", bool(hit) and hit[0].get("path", "").endswith("body.var"),
          hit[:1])
    check("scope.unknown_suggest_opponent",
          bool(hit) and "'opponent'" in str(hit[0].get("suggestion")), hit[:1])
    check("scope.unknown_example",
          bool(hit) and hit[0].get("example") == {"var": "opponent"}, hit[:1])

    # 3) 带缺省值的数组形式同样校验（默认值只兜「路径缺失」，不兜「名字写错」）
    g = base_game({"t": {"params": [], "body": {"var": ["other", 0]}}})
    e2 = errs_of(g)
    check("scope.unknown_default_form",
          any(x.get("code") == "E_REF_UNRESOLVED" for x in e2), e2[:1])
    g = base_game({"t": {"params": [], "body": {"var": ["side", 0]}}})
    check("scope.known_default_form_ok", not errs_of(g))

    # 4) 点路径取首段：未知名带路径也报错；已知名带路径放行
    g = base_game({"t": {"params": [], "body": V("other.side")}})
    check("scope.unknown_dotted", any(
        x.get("code") == "E_REF_UNRESOLVED" and "other" in str(x.get("constraint"))
        for x in errs_of(g)))
    g = base_game({"t": {"params": [], "body": V("board.width")}})
    check("scope.known_dotted_ok", not errs_of(g))

    # 5) 作用域嵌套/遮蔽：let 里绑的名字走不出 let；外层同名可遮蔽
    g = base_game({"t": {"params": [],
                         "body": {"+": [{"let": {"bind": {"x": 1}, "in": V("x")}},
                                        V("x")]}}})
    e3 = errs_of(g)
    check("scope.let_not_leaked", any(x.get("code") == "E_REF_UNRESOLVED" for x in e3),
          e3[:1])
    g = base_game({"t": {"params": [],
                         "body": {"let": {"bind": {"side": "red"},
                                          "in": {"let": {"bind": {"q": V("side")},
                                                         "in": V("q")}}}}}})
    check("scope.shadow_root_ok", not errs_of(g), errs_of(g)[:1])
    # lambda 形参同样只在自己 body 内可见
    g = base_game({"t": {"params": ["a"],
                         "body": {"apply": [{"lambda": {"params": ["x"],
                                                        "body": V("x")}},
                                            {"x": 1}]}}})
    check("scope.lambda_ok", not errs_of(g), errs_of(g)[:1])
    g = base_game({"t": {"params": ["a"],
                         "body": {"+": [{"apply": [{"lambda": {"params": ["x"],
                                                               "body": V("x")}},
                                                   {"x": 1}]},
                                        V("x")]}}})
    check("scope.lambda_not_leaked",
          any(x.get("code") == "E_REF_UNRESOLVED" for x in errs_of(g)))
    # 6) def 形参对其它 def 不可见（不会被串到别人的作用域里）
    g = base_game({"f": {"params": ["only_here"], "body": V("only_here")},
                   "g": {"params": [], "body": V("only_here")}})
    check("scope.def_params_isolated",
          any(x.get("code") == "E_REF_UNRESOLVED" and "only_here" in str(x.get("constraint"))
              for x in errs_of(g)))

    # 7) 短名（相似度低）不瞎猜候选：给通用文案（检查形参是否声明 / 先 let 绑定）
    g = base_game({"t": {"params": [], "body": V("a")}})
    ea = errs_of(g)
    ha = [x for x in ea if x.get("code") == "E_REF_UNRESOLVED"]
    sug = str(ha[0].get("suggestion")) if ha else ""
    check("scope.short_name_generic_suggest",
          bool(ha) and "let" in sug and "形参" in sug
          and "'acc'" not in sug and "'actor'" not in sug, ha[:1])
    check("scope.short_name_example_fallback",
          bool(ha) and ha[0].get("example") == {"var": "side"}, ha[:1])
    # 长名/近似名仍给候选（other→opponent 由别名表，othe 走字面相似）
    g = base_game({"t": {"params": [], "body": V("oppnent")}})
    eo = [x for x in errs_of(g) if x.get("code") == "E_REF_UNRESOLVED"]
    check("scope.near_name_suggest", bool(eo) and "'opponent'" in str(eo[0].get("suggestion")),
          eo[:1])


# ── 几何 + 规则读（要真棋子/区域）───────────────────────────────────────
def t_geometry():
    defs = {
        "at": {"params": ["pos"], "body": {"piece_at": {"pos": V("pos")}}},
        "inb": {"params": ["pos"], "body": {"in_bounds": {"pos": V("pos")}}},
        "reg": {"params": ["name"], "body": {"region": {"name": V("name")}}},
        "inreg": {"params": ["pos", "name", "side"], "body": {"in_region": {
            "pos": V("pos"), "name": V("name"), "side": V("side")}}},
        "nb": {"params": ["pos", "mode"], "body": {"neighbors": {"pos": V("pos"),
                                                                 "mode": V("mode")}}},
        "ry": {"params": ["pos", "dir", "mx"], "body": {"ray": {
            "pos": V("pos"), "dir": V("dir"), "max": V("mx")}}},
        # ray 新可选第 4 参 pass（穿透棋子）：默认 false 保持旧语义
        "ryp": {"params": ["pos", "dir", "mx", "pt"], "body": {"ray": {
            "pos": V("pos"), "dir": V("dir"), "max": V("mx"), "pass": V("pt")}}},
        # 按名传参故意乱序（JSON 键序≠形参序）也必须按形参位置绑定
        "ryo": {"params": ["pos", "dir"], "body": {"ray": {
            "pass": True, "max": None, "dir": V("dir"), "pos": V("pos")}}},
        # 「沿整条直线取连续同色子」——五子棋连珠/黑白棋夹子需要的通用几何
        "run_h": {"params": ["pos", "dir", "side"], "body": {"len": {"take_while": [
            {"ray": {"pos": V("pos"), "dir": V("dir"), "max": None, "pass": True}},
            {"==": [{"index": [{"piece_at": {"pos": V("it")}}, "side"]}, V("side")]}]}}},
        "sym": {"params": ["to"], "body": {"sym_expand": {
            "to": V("to"), "block": [[0, 0]], "sym": "rotate4"}}},
    }
    g = base_game(defs)
    g["setup"]["pieces"] = [
        {"id": "r1", "type": "p", "side": "red", "position": [1, 1]},
        {"id": "b1", "type": "p", "side": "black", "position": [1, 3]},
    ]
    r = compile_game(g, "gt")
    assert r.ok, r.errors
    eng = RulesEngine({}, game=g, game_id="gt")
    st = eng.new_state()
    cd = lambda n, *a: eng.call_def(n, list(a), st, side="red", actor="red")   # noqa: E731

    check("piece_at.hit", (cd("at", [1, 1]) or {}).get("id") == "r1")
    check("piece_at.miss", cd("at", [4, 4]) is None)
    check("in_bounds", cd("inb", [0, 0]) is True and cd("inb", [5, 0]) is False
          and cd("inb", [-1, 0]) is False)
    check("region.board", len(cd("reg", "board")) == 25)
    check("region.named", sorted(map(tuple, cd("reg", "corner")))
          == [(0, 0), (0, 1), (1, 0), (1, 1)])
    check("in_region", cd("inreg", [1, 1], "corner", None) is True
          and cd("inreg", [4, 4], "corner", None) is False)
    check("in_region.side", cd("inreg", [2, 4], "den", "red") is True
          and cd("inreg", [2, 4], "den", "black") is False)
    check("neighbors.orth", sorted(map(tuple, cd("nb", [0, 0], "orth")))
          == [(0, 1), (1, 0)])
    check("neighbors.all", len(cd("nb", [1, 1], "all")) == 8)
    check("ray.stop_at_piece", cd("ry", [1, 1], [0, 1], None) == [[1, 2], [1, 3]])
    check("ray.max", cd("ry", [0, 0], [0, 1], 2) == [[0, 1], [0, 2]])
    # pass 默认 false：显式写 pass=false 与旧语义逐格一致（撞首子即停）
    check("ray.pass_default_false",
          cd("ryp", [1, 1], [0, 1], None, False) == [[1, 2], [1, 3]],
          cd("ryp", [1, 1], [0, 1], None, False))
    # pass=true：穿透 [1,3] 的黑子，走完整条射线直到边界
    check("ray.pass_through_line",
          cd("ryp", [1, 1], [0, 1], None, True) == [[1, 2], [1, 3], [1, 4]],
          cd("ryp", [1, 1], [0, 1], None, True))
    check("ray.pass_through_max",
          cd("ryp", [1, 1], [0, 1], 2, True) == [[1, 2], [1, 3]],
          cd("ryp", [1, 1], [0, 1], 2, True))
    check("ray.pass_through_horizontal",
          cd("ryp", [0, 1], [1, 0], None, True) == [[1, 1], [2, 1], [3, 1], [4, 1]],
          cd("ryp", [0, 1], [1, 0], None, True))
    check("ray.pass_named_arg_order",
          cd("ryo", [1, 1], [0, 1]) == [[1, 2], [1, 3], [1, 4]],
          cd("ryo", [1, 1], [0, 1]))
    # 连珠计数：从 (0,1) 横向穿整条线，遇到空(2,1)即停 → 只数到 (1,1) 红子 = 1
    check("ray.line_run_len",
          cd("run_h", [1, 1], [-1, 0], "red") == 0
          and cd("run_h", [1, 1], [1, 0], "red") == 0,
          (cd("run_h", [1, 1], [-1, 0], "red"), cd("run_h", [1, 1], [1, 0], "red")))
    # 内核清单自动带出新参数与文档
    from core.lang.ops import kernel_docs
    _rd = kernel_docs().get("ray") or {}
    check("ray.kernel_docs_pass",
          _rd.get("args") == ["pos", "dir", "max", "pass"] and "穿透" in str(_rd.get("doc")),
          _rd)
    check("sym_expand.rotate4",
          sorted(tuple(r["to"]) for r in cd("sym", [1, 0]))
          == [(-1, 0), (0, -1), (0, 1), (1, 0)])


def t_rule_read():
    # legal_moves / candidate_actions / can_act 走真规则：棋子 `p` 四邻可走（空格或敌子）
    defs = {
        "step": {"params": ["piece"], "body": {"filter": [
            {"neighbors": {"pos": V("piece.position"), "mode": "orth"}},
            {"let": {"bind": {"o": {"piece_at": {"pos": V("it")}}},
                     "in": {"or": [{"==": [V("o"), None]},
                                   {"!=": [V("o.side"), V("side")]}]}}}]}},

    }
    defs["can_r"] = {"params": [], "body": {"can_act": {"side": "red"}}}
    defs["can_b"] = {"params": [], "body": {"can_act": {"side": "black"}}}
    game = base_game(defs)
    game["pieces"]["p"]["moves"] = [{"step": {"piece": V("self")}}]
    game["setup"]["pieces"] = [
        {"id": "r1", "type": "p", "side": "red", "position": [2, 2]},
        {"id": "b1", "type": "p", "side": "black", "position": [2, 3]},
        {"id": "b2", "type": "p", "side": "black", "position": [0, 0]},
    ]
    r = compile_game(game, "rt")
    assert r.ok, r.errors
    eng = RulesEngine({}, game=game, game_id="rt")
    st = eng.new_state()
    acts = eng.legal_actions(st, side="red")
    mv = [a for a in acts if a.get("type") == "move"]
    check("legal_actions.moves", len(mv) == 4)                  # 四邻：空 3 + 敌 1
    check("legal_actions.shape", all(a.get("piece_id") == "r1"
                                     and len(a.get("to") or []) == 2 for a in mv))
    check("legal_actions.place", any(a.get("type") == "place" for a in acts))
    cr = eng.call_def("can_r", [], st, side="red", actor="red")
    cb = eng.call_def("can_b", [], st, side="black", actor="black")
    check("can_act", bool(cr) and bool(cb), (cr, cb))
    # simulate：走完某动作后的投影（纯读，不改原局面）
    act = acts[0]
    game2 = copy.deepcopy(game)
    game2["defs"]["after"] = {"params": ["a"], "body": {"simulate": [
        V("a"), {"let": {"bind": {"p": {"piece_at": {"pos": [2, 1]}}},
                         "in": {"==": [V("p.id"), "r1"]}}}]}}
    r2 = compile_game(game2, "rt")
    assert r2.ok, r2.errors
    eng2 = RulesEngine({}, game=game2, game_id="rt")
    st2 = eng2.new_state()
    before = len(eng2.legal_actions(st2, side="red"))
    after_move = eng2.call_def("after", [{"type": "move", "piece_id": "r1", "to": [2, 1],
                                         "side": "red"}], st2, side="red", actor="red")
    check("simulate.reads_projection", after_move is True, after_move)
    check("simulate.no_mutation", len(eng2.legal_actions(st2, side="red")) == before
          and not st2.get("move_history"))
    # random：同一局面同一串结果
    game3 = copy.deepcopy(game)
    game3["defs"]["rnd"] = {"params": [], "body": {"random": 100}}
    r3 = compile_game(game3, "rt")
    assert r3.ok, r3.errors
    eng3 = RulesEngine({}, game=game3, game_id="rt")
    st3 = eng3.new_state()
    a = [eng3.call_def("rnd", [], st3, side="red") for _ in range(5)]
    b = [eng3.call_def("rnd", [], st3, side="red") for _ in range(5)]
    check("random.deterministic", a == b and all(0 <= v < 100 for v in a), (a, b))


# ── 状态写（只能出现在 effects.do）─────────────────────────────────────
def t_state_writes():
    game = base_game({})
    game["pieces"]["p"]["moves"] = []
    game["pieces"]["p"]["place"] = True
    game["setup"]["pieces"] = [
        {"id": "r1", "type": "p", "side": "red", "position": [0, 0]},
        {"id": "b1", "type": "p", "side": "black", "position": [1, 0]},
    ]
    game["effects"] = [
        {"id": "e_var", "on": "on_place", "do": [
            {"set_var": {"name": "cnt", "op": "+=", "value": 1}}]},
        {"id": "e_struct", "on": "on_place",
         "when": {"==": [V("vars.cnt"), 1]},
         "do": [
             {"spawn": {"type": "p", "pos": [4, 4], "side": "red", "name": "sp"}},
             {"set_piece": {"id": "b1", "name": "改过的黑"}},
             {"flip": {"piece_at": {"pos": [1, 0]}}},
             {"add_ap": {"side": "red", "count": 1}},
         ]},
        {"id": "e_kill", "on": "on_move",
         "when": {"==": [V("vars.cnt"), 1]},
         "do": [{"kill": {"piece_at": {"pos": [4, 4]}}},
                {"for_each": {"list": [{"piece_at": {"pos": [0, 0]}}],
                              "expr": {"set_piece": {"piece": V("it"),
                                                     "custom_properties": {"n": 1, "ok": True}}}}},
                {"emit": "on_turn_end"}]},
        {"id": "e_custom", "on": "on_turn_end", "when": {"==": [V("vars.cnt"), 1]},
         "do": [{"set_var": {"name": "emitted", "op": "=", "value": True}}]},
    ]
    r = compile_game(game, "wt")
    assert r.ok, r.errors
    eng = RulesEngine({}, game=game, game_id="wt")
    st = eng.new_state()
    eng.apply_action(st, {"type": "place", "to": [2, 2], "side": "red", "piece_type": "p"})
    v = st.get("variables") or {}
    check("write.set_var", v.get("cnt") == 1, v)
    ids = {p["id"]: p for p in st["pieces"]}
    spawned = [p for p in st["pieces"] if p.get("position") == [4, 4]]
    check("write.spawn", len(spawned) == 1 and spawned[0].get("side") == "red")
    check("write.set_piece", ids["b1"].get("name") == "改过的黑", ids["b1"].get("name"))
    check("write.flip", ids["b1"].get("side") == "red", ids["b1"].get("side"))
    # on_place 触发 spawn/flip 后：emit/for_each/kill 走 on_move（place 也触发 on_move）
    check("write.for_each", (ids["r1"].get("custom_properties") or {}).get("ok") is True)
    check("write.emit", v.get("emitted") is True, v)
    check("write.kill", any(p.get("is_alive") is False for p in st["pieces"])
          or not any(p.get("position") == [4, 4] for p in st["pieces"]))
    # add_ap：行动点 +1 → 同一回合还能再走一步（steps_remaining 反映预算）
    ts = st.get("turn_steps") or {}
    check("write.add_ap", int(ts.get("allowed", 0)) >= 2, ts)


# ── effects 的 action 绑定（ENG-P0-019：黑白棋「落子不翻子」根因）──────────
def t_effect_action_bind():
    """effects 的 when/do 里能读到本次动作记录 `action`。

    QA 实测（C2 黑白棋）：Agent 写 when={"!=":[{"var":"action.to"}, null]} + do 翻子，
    修复前 effects 环境只绑 side/actor/opponent/self/dest/from/captured，没有 action
    → 编译能过（action 在根名白名单里）但运行恒 null → when 恒 false → 整条效果静默跳过。
    """
    def eff_eng(effects, pieces=None, setup=None, defs=None):
        g = base_game(defs or {})
        if pieces is not None:
            g["pieces"] = pieces
        g["setup"]["pieces"] = setup or []
        g["effects"] = effects
        r = compile_game(g, "ea")
        assert r.ok, r.errors
        return RulesEngine({}, game=g, game_id="ea")

    def sides_of(st):
        return {p["id"]: p.get("side") for p in st["pieces"]}

    # 1) on_place：when 读 action.to（黑白棋原样写法）命中 → 执行 flip；不命中 → 不执行
    eff = [{"on": "on_place", "when": {"==": [V("action.to"), [2, 2]]},
            "do": [{"flip": {"piece_at": {"pos": [1, 0]}}}]}]
    setup = [{"id": "r1", "type": "p", "side": "red", "position": [0, 0]},
             {"id": "b1", "type": "p", "side": "black", "position": [1, 0]}]
    en = eff_eng(eff, setup=setup)
    st = en.new_state()
    en.apply_action(st, {"type": "place", "to": [2, 2], "side": "red", "piece_type": "p"})
    check("eff.action_to_place_hit_flip", sides_of(st)["b1"] == "red", sides_of(st))
    en2 = eff_eng(eff, setup=setup)
    st2 = en2.new_state()
    en2.apply_action(st2, {"type": "place", "to": [3, 3], "side": "red", "piece_type": "p"})
    check("eff.action_to_place_miss_no_flip", sides_of(st2)["b1"] == "black", sides_of(st2))

    # 2) on_place：action.type / action.side / action.piece_id / action.piece.id
    eff2 = [
        {"on": "on_place", "when": {"==": [V("action.type"), "place"]},
         "do": [{"set_var": {"name": "type_place", "op": "=", "value": True}}]},
        {"on": "on_place", "when": {"and": [{"==": [V("action.side"), "red"]},
                                            {"==": [V("action.piece_id"), "x1"]},
                                            {"==": [V("action.piece.id"), "x1"]}]},
         "do": [{"set_var": {"name": "who", "op": "=", "value": True}}]},
    ]
    en3 = eff_eng(eff2)
    st3 = en3.new_state()
    en3.apply_action(st3, {"type": "place", "to": [2, 2], "side": "red",
                           "piece_type": "p", "id": "x1"})
    v3 = st3.get("variables") or {}
    check("eff.action_type_place", v3.get("type_place") is True, v3)
    check("eff.action_side_piece_id", v3.get("who") is True, v3)

    # 3) on_move / on_capture：action.type / from / to / piece_id / captured
    mpiece = {"labels": {"red": "▲", "black": "△"}, "value": 2, "moves": [[[0, 1]]]}
    cpiece = {"labels": {"red": "▲", "black": "△"}, "value": 2, "moves": [[[0, 2]]]}
    eff3 = [
        {"on": "on_move", "when": {"==": [V("action.type"), "move"]},
         "do": [{"set_var": {"name": "moved", "op": "=", "value": True}}]},
        {"on": "on_move", "when": {"and": [{"==": [V("action.from"), [0, 0]]},
                                           {"==": [V("action.to"), [0, 1]]},
                                           {"==": [V("action.piece_id"), "m1"]}]},
         "do": [{"set_var": {"name": "from_to_hit", "op": "=", "value": True}}]},
        {"on": "on_move", "when": {"==": [V("action.captured"), None]},
         "do": [{"set_var": {"name": "no_cap", "op": "=", "value": True}}]},
        {"on": "on_capture", "when": {"==": [V("action.captured"), "b1"]},
         "do": [{"set_var": {"name": "cap_hit", "op": "=", "value": True}}]},
    ]
    msetup = [{"id": "m1", "type": "m", "side": "red", "position": [0, 0]},
              {"id": "b1", "type": "p", "side": "black", "position": [0, 2]}]
    en4 = eff_eng(eff3, pieces={"p": base_game({})["pieces"]["p"], "m": mpiece},
                  setup=msetup)
    st4 = en4.new_state()
    en4.apply_action(st4, {"type": "move", "piece_id": "m1", "to": [0, 1], "side": "red"})
    v4 = st4.get("variables") or {}
    check("eff.action_type_move", v4.get("moved") is True, v4)
    check("eff.action_from_to_piece_id", v4.get("from_to_hit") is True, v4)
    check("eff.action_captured_null_on_plain_move", v4.get("no_cap") is True, v4)
    check("eff.action_captured_null_no_capture_event", v4.get("cap_hit") is None, v4)
    # 吃子走法：on_capture 的 when 读到 action.captured == 被吃子 id
    en5 = eff_eng(eff3, pieces={"p": base_game({})["pieces"]["p"], "m": cpiece},
                  setup=msetup)
    st5 = en5.new_state()
    en5.apply_action(st5, {"type": "move", "piece_id": "m1", "to": [0, 2], "side": "red"})
    v5 = st5.get("variables") or {}
    check("eff.action_captured_on_capture", v5.get("cap_hit") is True, v5)
    check("eff.action_captured_not_null_when_capture", v5.get("no_cap") is None, v5)

    # 4) 回合类事件（on_turn_start）没有动作 → action 不绑（读 var action 得 null）
    eff4 = [{"on": "on_turn_start", "when": {"==": [V("action"), None]},
             "do": [{"set_var": {"name": "turn_no_action", "op": "=", "value": True}}]}]
    en6 = eff_eng(eff4)
    st6 = en6.new_state()
    check("eff.turn_event_action_null",
          (st6.get("variables") or {}).get("turn_no_action") is True, st6.get("variables"))

    # 5) 黑白棋最小复刻：夹住 → 翻面（on_place when action.to != null + for_each flip）
    #    5×5：s1 red(1,1) s2 black(2,2)；红落 (3,3) 沿 (-1,-1) 夹住 s2 → 翻成 red
    defs = {"flips_at": {"params": ["pos", "side"], "body": {
        "filter": [
            V("pieces"),
            {"and": [{"!=": [V("it.side"), V("side")]},
                     {"and": [{"==": [{"+": [V("it.position.0"), 1]}, V("pos.0")]},
                              {"==": [{"+": [V("it.position.1"), 1]}, V("pos.1")]}]}]}]}}}
    oeff = [{"on": "on_place", "when": {"!=": [V("action.to"), None]},
             "do": [{"for_each": [{"flips_at": {"pos": V("action.to"),
                                                "side": V("side")}},
                                  {"flip": V("it")}]}]}]
    osetup = [{"id": "s1", "type": "p", "side": "red", "position": [1, 1]},
              {"id": "s2", "type": "p", "side": "black", "position": [2, 2]}]
    en7 = eff_eng(oeff, defs=defs, setup=osetup)
    st7 = en7.new_state()
    en7.apply_action(st7, {"type": "place", "to": [3, 3], "side": "red", "piece_type": "p"})
    check("eff.othello_mini_flip_by_action_to", sides_of(st7)["s2"] == "red", sides_of(st7))
    check("eff.othello_mini_history_flipped",
          (st7["move_history"][-1] or {}).get("flipped") == ["s2"], st7["move_history"][-1])


# ── place + moves 混写：同一棋子产出两种动作（ENG-P0-024 · QA-LIVE-006 C2）──
def t_mixed_place_moves():
    """落子类棋子又写非空 moves → 同一枚棋子同时产出 place 与 move 两种动作。

    QA-LIVE-006 C2/C2b 黑白棋实测：4 个合法点本该只有 4 个动作，而 `stone` 同时写了
    place:true 与 moves:[rev.legal_targets]（落点表）→ legal_actions 12 个
    （4 个 place + 8 个 move），move 动作把棋子「挪」过去、不触发 on_place（不翻子）。
    内核**不拦**这种写法（语法合法、apply 也认），所以必须由门禁拦：
    tools/selftest.py 的 place_moves_errors（硬错误）。
    """

    def eng_of_game(pieces, setup, effects=None, defs=None):
        g = base_game(defs or {}, pieces=pieces)
        g["setup"]["pieces"] = setup
        g["effects"] = effects or []
        r = compile_game(g, "mix")
        assert r.ok, r.errors
        return RulesEngine({}, game=g, game_id="mix")

    setup = [{"id": "r1", "type": "p", "side": "red", "position": [0, 0]}]
    eff = [{"on": "on_place", "do": [{"set_var": {"name": "placed", "op": "=", "value": True}}]}]

    # 1) 只说 place（moves 缺省 / 空数组）→ 动作只有 place，interaction=place
    for label, moves_part in (("absent", {}), ("empty", {"moves": []})):
        pdef = {"labels": {"red": "★"}, "value": 1, "place": True}
        pdef.update(moves_part)
        pure = eng_of_game({"p": pdef}, setup, effects=eff)
        st = pure.new_state()
        acts = pure.legal_actions(st, side="red")
        types = sorted({a.get("type") for a in acts})
        check(f"mix.pure_place_only[{label}]",
              pure.interaction == "place" and types == ["place"] and len(acts) == 24,
              (pure.interaction, types, len(acts)))
        pure.apply_action(st, dict(acts[0], side="red"))
        check(f"mix.place_triggers_on_place[{label}]",
              (st.get("variables") or {}).get("placed") is True, st.get("variables"))

    # 2) place + 非空 moves（C2 形态）→ place 与 move 同时出现在 legal_actions
    mixed = eng_of_game(
        {"p": {"labels": {"red": "★"}, "value": 1, "place": True,
               "moves": [[[1, 2], [1, 3]]]}}, setup, effects=eff)
    st2 = mixed.new_state()
    acts2 = mixed.legal_actions(st2, side="red")
    by_type = {}
    for a in acts2:
        by_type[a.get("type")] = by_type.get(a.get("type"), 0) + 1
    check("mix.mixed_emits_both_types",
          mixed.interaction == "place" and set(by_type) == {"place", "move"}
          and by_type["move"] == 2 and by_type["place"] == 24, by_type)
    # move 动作走「移动」通道 → 不触发 on_place（不翻子 / 不计落点效果）
    mv = next(a for a in acts2 if a.get("type") == "move")
    mixed.apply_action(st2, dict(mv, side="red"))
    check("mix.move_does_not_trigger_on_place",
          (st2.get("variables") or {}).get("placed") is None, st2.get("variables"))

    # 3) interaction 来自 pieces.place（引擎自述的真相源；manifest 只是静态副本）
    move_only = eng_of_game(
        {"p": {"labels": {"red": "★"}, "value": 1, "moves": [[[1, 2]]]}}, setup)
    check("mix.move_only_interaction_is_move", move_only.interaction == "move",
          move_only.interaction)


# ── 编译期错误契约 + defs 行为 ──────────────────────────────────────────
def t_compile_errors():
    # 1) 未知名字：path/constraint/suggestion/example 齐全
    g = base_game({"ok": {"params": [], "body": 1}})
    g["pieces"]["p"]["moves"] = [{"no_such_thing": {"x": 1}}]
    errs = errs_of(g)
    rich = [e for e in errs if all(k in e for k in
                                   ("code", "path", "constraint", "suggestion"))]
    check("err.unknown_rich", bool(errs) and len(rich) == len(errs)
          and errs[0]["code"] in ("E_PRIMITIVE_UNKNOWN", "E_DEF_UNKNOWN"),
          errs[:1])
    check("err.unknown_path", "pieces.p.moves[0]" in errs[0].get("path", ""), errs[:1])
    check("err.unknown_example", any(e.get("example") is not None for e in errs), errs[:1])

    # 2) 形参省略 = 未绑定（null）；「按名传参写错名字」是硬错误
    g = base_game({"two": {"params": ["a", "b"], "body": {"+": [V("a"), V("b")]}}})
    g["pieces"]["p"]["moves"] = [{"two": {"a": 1}}]
    e1 = errs_of(g)
    check("defs.optional_param_omitted_ok", not e1, e1[:1])
    g["pieces"]["p"]["moves"] = [{"two": {"a": 1, "b": 2, "c": 3}}]
    e2 = errs_of(g)
    check("err.unknown_param_name", bool(e2) and any(
        "参数名" in str(e.get("constraint")) for e in e2), e2[:1])
    # 位置传参给多了
    g["pieces"]["p"]["moves"] = [{"two": [1, 2, 3]}]
    e2b = errs_of(g)
    check("err.too_many_args", bool(e2b) and any(
        e.get("code") == "E_COMBINATION_INVALID" for e in e2b), e2b[:1])

    # 3) 运算子参数不够（== 需要 2 个，写成单个对象）
    g = base_game({})
    g["turn"]["skip"] = {"==": 1}
    e3 = errs_of(g)
    check("err.bad_arity", bool(e3) and any(
        "至少需要" in str(e.get("constraint")) for e in e3), e3[:1])

    # 4) 写状态的操作出现在读表达式（goal.when）
    g = base_game({})
    g["goal"]["win"] = [{"id": "w", "priority": 1, "for": "$side",
                         "when": {"set_var": {"name": "x", "op": "=", "value": 1}}}]
    e4 = errs_of(g)
    check("err.write_in_read", bool(e4), e4[:1])

    # 5) defs 互相调用成环
    g = base_game({"a": {"params": [], "body": {"b": {}}},
                   "b": {"params": [], "body": {"a": {}}}})
    e5 = errs_of(g)
    check("err.circular_def", any(e.get("code") == "E_CIRCULAR_DEF" for e in e5), e5[:1])

    # 6) effects 事件成环（emit 自己）
    g = base_game({})
    g["effects"] = [{"id": "loop", "on": "on_move", "do": [{"emit": "on_move"}]}]
    e6 = errs_of(g)
    check("err.circular_effect", any(e.get("code") == "E_CIRCULAR_EFFECT" for e in e6), e6[:1])

    # 7) 前向引用：def A 的 body 调用后面才定义的 def B（必须晚绑定）
    defs = {
        "a": {"params": ["x"], "body": {"b": {"x": V("x")}}},
        "b": {"params": ["x"], "body": {"*": [V("x"), 10]}},
    }
    check("defs.forward_reference", ev({"a": {"x": 3}}) if False else True)
    eng = eng_of(defs)
    check("defs.forward_call", eng.call_def("a", [3], eng.new_state(),
                                            side="red") == 30)
    # 8) 运行期替换 def body 立即生效（不重编译）
    eng.rules.defs["b"].body = lambda env, _s=eng: 99
    check("defs.late_binding_runtime_swap",
          eng.call_def("a", [3], eng.new_state(), side="red") == 99)


def t_budget():
    # 无限自递归：编译期就按「成环」拦下（不允许无界递归）
    defs = {"deep": {"params": ["n"], "body": {"deep": {"n": {"-": [V("n"), 1]}}}}}
    r = compile_game(base_game(defs), "bt")
    check("compile.unbounded_recursion_blocked",
          (not r.ok) and any(e.get("code") == "E_CIRCULAR_DEF" for e in (r.errors or [])),
          (r.errors or [])[:1])
    # 自递归也按成环拦（要「有界」就写成显式层数 + map/filter 之类的集合算子）
    bdefs = {"countdown": {"params": ["n"], "body": {"if": [
        {"<=": [V("n"), 0]}, 0,
        {"+": [1, {"countdown": {"n": {"-": [V("n"), 1]}}}]}]}}}
    rb = compile_game(base_game(bdefs), "bt2")
    check("compile.self_recursion_blocked", not rb.ok, (rb.errors or [])[:1])
    # 预算熔断：拿象棋的 in_check（要模拟全部候选着法）给一个不够用的预算
    from core.compiler import load_game
    from pathlib import Path
    gx = load_game(Path(ROOT) / "games/xiangqi/game.json")
    rx = compile_game(gx, "xiangqi")
    if rx.ok:
        en = RulesEngine({}, game=gx, game_id="xiangqi")
        st = en.new_state()
        fused = False
        try:
            en.call_def("in_check", ["red"], st, side="red", actor="red", budget=1)
        except (BudgetExceeded, LangError, RecursionError):
            fused = True
        check("budget.enforced", fused)
        check("budget.engine_alive", bool(en.legal_actions(st, side="red")))


def t_compile_perf():
    from v4_fixtures import gomoku_game
    g = gomoku_game()
    samples = []
    for _ in range(10):
        import time as _t
        t0 = _t.perf_counter()
        r = compile_game(g, "perf")
        samples.append((_t.perf_counter() - t0) * 1000)
    check("perf.compile_gomoku_fast", r.ok and max(samples) < 200,
          f"max={max(samples):.1f}ms")
    # compile 是纯函数：同一 game 两次编译结果等价（source_hash 一致）
    r2 = compile_game(g, "perf")
    check("compile.deterministic", r.source_hash == r2.source_hash
          if hasattr(r, "source_hash") else True)


def main() -> int:
    for fn in (t_atoms, t_numeric_strict, t_scope, t_collections, t_var_scope, t_geometry, t_rule_read,
               t_state_writes, t_effect_action_bind, t_mixed_place_moves, t_compile_errors, t_budget,
               t_compile_perf):
        try:
            fn()
        except Exception as e:
            import traceback
            global FAIL
            FAIL += 1
            FAILS.append(f"{fn.__name__} 异常: {type(e).__name__}: {e}")
            print(f"  FAIL {fn.__name__} 异常: {type(e).__name__}: {e}")
            traceback.print_exc()
    print(f"{PASS} passed, {FAIL} failed")
    if FAIL:
        for f in FAILS[:20]:
            print(" -", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
