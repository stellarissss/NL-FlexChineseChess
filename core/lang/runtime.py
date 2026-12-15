"""v4 内核运行时：作用域链 / 函数值 / 求值根 / 预算。

设计要点（性能即功能）：
  · 作用域用「链式 Env + 小 dict」而不是拷贝：子作用域只放 2~3 个名字，
    查不到就沿 parent 走。谓词每元素一个子 Env，开销 ~0.2µs。
  · 表达式编译成闭包（node(env) -> value），求值就是一次函数调用。
  · Runtime 挂在每个 Env 的 rt 槽上（不查表），集中放 view / budget / engine /
    journal（AI 搜索的撤销日志）。
"""
from __future__ import annotations

import random as _random
from typing import Any, Dict, Optional


class LangError(Exception):
    """语言层运行期错误（结构非法、类型不可用等）。"""


class BudgetExceeded(Exception):
    """求值预算耗尽：用于 AI 试探昂贵目标时主动放弃（绝不影响正式对局判定）。"""


_MISSING = object()


class Env:
    __slots__ = ("vars", "parent", "rt", "st")

    def __init__(self, vars: Optional[dict] = None, parent: "Optional[Env]" = None):
        v = {} if vars is None else vars
        self.vars = v
        self.parent = parent
        if parent is not None:
            self.rt = parent.rt
            st = v.get("state", _MISSING)
            self.st = parent.st if st is _MISSING else st
        else:
            self.rt = None
            self.st = v.get("state")


def lookup(env: "Env", name: str) -> Any:
    """沿作用域链找名字；找不到返回 None（语言层把未绑定名当 null）。"""
    e = env
    while e is not None:
        v = e.vars
        if name in v:
            return v[name]
        e = e.parent
    return None


class Fn:
    """函数值：一段已编译表达式 + 定义处作用域（闭包）。

    names：显式形参（lambda 声明）。谓词调用（绑定 it/idx）时按顺序也绑到形参名上，
    所以 {"lambda": {"params": ["cell"], "body": ...}} 既能被 it 也能被 cell 取到。
    """

    __slots__ = ("node", "env", "names")

    def __init__(self, node, env: "Env", names=()):
        self.node = node
        self.env = env
        self.names = names

    def call(self, bindings: Optional[dict] = None) -> Any:
        names = self.names
        if names and bindings:
            it = bindings.get("it")
            idx = bindings.get("idx", 0)
            for i, nm in enumerate(names):
                if nm in bindings:
                    continue
                if i == 0 and "it" in bindings:
                    bindings[nm] = it
                elif i == 1 and "idx" in bindings:
                    bindings[nm] = idx
        return self.node(Env(bindings or {}, self.env))

    def call_it(self, it, idx: int = 0) -> Any:
        """谓词快路径：等价于 call({"it": it, "idx": idx})，少一次 dict 判断。"""
        if not self.names:
            return self.node(Env({"it": it, "idx": idx}, self.env))
        return self.call({"it": it, "idx": idx})

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return "<fn>"


class Runtime:
    """一次求值根共享的运行态：棋盘视图 / 预算 / 引擎入口 / 撤销日志。"""

    __slots__ = ("view", "budget", "engine", "board", "sides", "meta",
                 "journal", "_rnd")

    def __init__(self, view, engine=None, board=None, sides=(), meta=None,
                 budget=None, journal=None):
        self.view = view
        self.budget = budget
        self.engine = engine
        self.board = board
        self.sides = tuple(sides or ())
        self.meta = meta or {}
        self.journal = journal
        self._rnd = None

    def charge(self, n: int = 1) -> None:
        b = self.budget
        if b is not None:
            b -= n
            self.budget = b
            if b <= 0:
                raise BudgetExceeded()

    def view_for(self, state) -> Any:
        """取某个 state 的视图：主局面用 rt.view（随状态变更重建），仿真态自带 view。

        注意：state 是普通 dict 时**不能**按 id 缓存视图 —— 同一个 dict 会被原地
        改写（落子/翻转/吃子），缓存下来的旧视图会让 `pieces` / `piece_at` 看到
        过期的棋盘。主局面一律走 self.view，其它 dict 现建现用（View 建一次 ~3µs）。
        """
        v = getattr(state, "view", None)
        if v is not None:
            return v
        main = self.view
        if main is not None and main.state is state:
            return main
        from .geometry import View
        return View(state, self.board)

    def rnd(self) -> _random.Random:
        """随局面定种子的随机源（同一局面同一串结果；测试可复现）。"""
        r = self._rnd
        if r is None:
            h = 2166136261
            view = self.view
            for p in view.alive:
                pos = p.get("position") or (0, 0)
                h = (h * 1000003) ^ hash((p.get("id"), int(pos[0]), int(pos[1]), p.get("side")))
                h &= 0xFFFFFFFFFFFFFFFF
            h ^= hash(view.state.get("current_turn"))
            r = _random.Random(h)
            self._rnd = r
        return r


# ── 撤销日志（AI 搜索 make/unmake、simulate(expr) 的本地回滚）──────────
class Journal:
    """把一次动作引起的所有写入记成可回滚的日志。

    算子（set_piece/kill/flip/move_piece/set_var/add_ap/spawn）在写之前调用
    piece()/var()/scalar()/spawn() 留快照；rollback(mark) 逐条还原。
    """

    __slots__ = ("log",)

    def __init__(self):
        self.log = []

    def mark(self) -> int:
        return len(self.log)

    def piece(self, p: dict) -> None:
        self.log.append(("piece", p, dict(p)))

    def var(self, st: dict, name: str, old) -> None:
        variables = st.get("variables")
        if variables is None:
            variables = st["variables"] = {}
        self.log.append(("var", variables, name, name in variables, old))

    def scalar(self, obj: dict, key: str) -> None:
        self.log.append(("scalar", obj, key, key in obj, obj.get(key)))

    def spawn(self, st: dict) -> None:
        self.log.append(("spawn", st, len(st.get("pieces") or ())))

    def rollback(self, mark: int) -> None:
        log = self.log
        while len(log) > mark:
            e = log.pop()
            kind = e[0]
            if kind == "piece":
                obj, snap = e[1], e[2]
                obj.clear()
                obj.update(snap)
            elif kind == "var":
                variables, name, had, old = e[1], e[2], e[3], e[4]
                if had:
                    variables[name] = old
                else:
                    variables.pop(name, None)
            elif kind == "scalar":
                obj, key, had, old = e[1], e[2], e[3], e[4]
                if had:
                    obj[key] = old
                else:
                    obj.pop(key, None)
            elif kind == "spawn":
                st, n = e[1], e[2]
                pieces = st.get("pieces") or []
                del pieces[n:]


__all__ = ["Env", "Fn", "Runtime", "LangError", "BudgetExceeded", "lookup",
           "Journal"]
