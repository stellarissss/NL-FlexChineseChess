"""v4 通用性判例：五子棋 / 黑白棋 / 斗兽棋 的 game.json 数据（纯数据，零 Python 改动）。

这些不是「模板」，而是验证 v4 内核 + defs 语言表达力的**测试夹具**：
把象棋的 game.json 换成下面任意一份，引擎 / AI / 前端契约都必须照常工作
（交互方式变了、胜负条件变了、棋子会翻转会升级 —— 全在 JSON 里）。

每份夹具都是完整的 v4 game.json（可直接喂给 core.compiler.compile_game）。
"""
from __future__ import annotations

import copy
from typing import Any, Dict


def _V(name: str) -> Dict[str, Any]:
    return {"var": name}


def LET(binds: Dict[str, Any], body: Any) -> Dict[str, Any]:
    return {"let": {"bind": binds, "in": body}}


def IF(cond: Any, then: Any, els: Any) -> Dict[str, Any]:
    return {"if": [cond, then, els]}


def AND(*xs: Any) -> Dict[str, Any]:
    return {"and": list(xs)}


def NOT(x: Any) -> Dict[str, Any]:
    return {"not": x}


def K(_name: str, **kw: Any) -> Dict[str, Any]:
    return {_name: kw}


def POS(_name: str, *args: Any) -> Dict[str, Any]:
    return {_name: list(args)}


def _add_mul() -> Dict[str, Any]:
    return {
        "params": ["a", "d", "k"],
        "doc": "格坐标 a + d*k（向量缩放相加）",
        "body": [
            POS("+", _V("a.0"), POS("*", _V("d.0"), _V("k"))),
            POS("+", _V("a.1"), POS("*", _V("d.1"), _V("k"))),
        ],
    }


def _side_value_eval() -> Dict[str, Any]:
    """通用子力估值：己方子数和 − 对方子数和（棋子 value 默认 1）。"""
    return {"sum": [_V("pieces"), POS("*",
                                      IF(POS("==", _V("it.side"), _V("side")), 1, -1),
                                      _V("it.attrs.value"))]}


def _doubeast_eval() -> Dict[str, Any]:
    """斗兽棋估值（写在 game.json 的 ai.eval 里，属于棋种数据、不是引擎知识）：
    子力价值 + 向对方兽穴推进（red 向 y 变小、black 向 y 变大）。"""
    prog = IF(POS("==", _V("it.side"), "red"),
              POS("-", 8, _V("it.position.1")), _V("it.position.1"))
    return {"sum": [_V("pieces"), POS("*",
                                      IF(POS("==", _V("it.side"), _V("side")), 1, -1),
                                      POS("+", _V("it.attrs.value"),
                                          POS("*", prog, 0.5)))]}


# ── 五子棋（interaction=place · 15×15）────────────────────────────────
def gomoku_game(size: int = 15) -> Dict[str, Any]:
    dirs = [[1, 0], [0, 1], [1, 1], [1, -1]]
    return {
        "_schema": "v4",
        "meta": {"name": "五子棋", "description": "落子类玩法：五子连珠者胜",
                 "version": "4.0.0"},
        "board": {"size": [size, size]},
        "defs": {
            "add_mul": _add_mul(),
            "run_len": {
                "params": ["pos", "dir", "side"],
                "doc": "从 pos 起沿 dir 连续同方棋子数（最多 5）：take_while 遇断点即停",
                "body": POS("len", K("take_while", list=POS("range", 0, 5),
                                     expr=LET({"k": _V("it"),
                                               "cell": K("add_mul", a=_V("pos"), d=_V("dir"),
                                                         k=_V("it"))},
                                              POS("==", POS("index",
                                                            K("piece_at", pos=_V("cell")), "side"),
                                                  _V("side"))))),
            },
            "five": {
                "params": ["side"],
                "doc": "side 是否已经连成五子（任意己方棋子沿四方向之一连续 ≥5）",
                "body": POS("any", POS("filter", _V("pieces"),
                                       POS("==", _V("it.side"), _V("side"))),
                            LET({"p": _V("it.position")},
                                POS("any", dirs,
                                    LET({"d": _V("it")},
                                        POS("==",
                                            K("run_len", pos=_V("p"), dir=_V("d"),
                                              side=_V("side")), 5))))),
            },
        },
        "pieces": {
            "stone": {"labels": {"red": "●", "black": "○"}, "value": 1, "place": True},
        },
        "setup": {"pieces": []},
        "turn": {"order": ["red", "black"], "first": "red", "action_points": 1},
        "goal": {
            "win": [{"id": "five_in_row", "display": "五子连珠", "priority": 1,
                     "for": "$side", "when": K("five", side=_V("side"))}],
            "lose": [], "draw": [],
        },
        "effects": [],
        "ai": {
            "difficulty": "medium", "human_side": "red",
            "levels": {"easy": {"depth": 1, "randomness": 0.2},
                       "medium": {"depth": 2, "randomness": 0.0},
                       "hard": {"depth": 3, "randomness": 0.0}},
            "eval": _side_value_eval(),
        },
    }


# ── 黑白棋（interaction=place · 8×8 · 落子夹击翻转）──────────────────
def othello_game() -> Dict[str, Any]:
    dirs = [[1, 0], [-1, 0], [0, 1], [0, -1], [1, 1], [1, -1], [-1, 1], [-1, -1]]
    return {
        "_schema": "v4",
        "meta": {"name": "黑白棋", "description": "落子夹击翻转，终局子多者胜",
                 "version": "4.0.0"},
        "board": {"size": [8, 8]},
        "defs": {
            "add_mul": _add_mul(),
            "flip_line": {
                "params": ["pos", "d", "side"],
                "doc": "沿 d 方向被夹住、落子后要翻转的对方棋子 id 列表",
                "body": LET({
                    "run": K("take_while", list=POS("range", 1, 9), expr=LET({
                        "p": K("piece_at", pos=K("add_mul", a=_V("pos"), d=_V("d"),
                                                 k=_V("it"))),
                    }, AND(POS("!=", _V("p"), None),
                           POS("!=", POS("index", _V("p"), "side"), _V("side"))))),
                    "endp": K("piece_at", pos=K("add_mul", a=_V("pos"), d=_V("d"),
                                                k=POS("+", POS("len", _V("run")), 1))),
                }, IF(AND(POS("!=", _V("endp"), None),
                          POS("==", POS("index", _V("endp"), "side"), _V("side"))),
                     POS("map", _V("run"),
                         POS("index",
                             K("piece_at", pos=K("add_mul", a=_V("pos"), d=_V("d"),
                                                 k=_V("it"))),
                             "id")),
                     [])),
            },
            "flips_at": {
                "params": ["pos", "side"],
                "doc": "在 pos 落 side 子时会被翻的对方棋子 id（八方向合并）",
                "body": POS("flatten", POS("map", dirs,
                                           K("flip_line", pos=_V("pos"), d=_V("it"),
                                             side=_V("side")))),
            },
            "has_flip": {
                "params": ["pos", "side"],
                "doc": "pos 是否是 side 的合法落点（至少翻一子）",
                "body": POS(">", POS("len", K("flips_at", pos=_V("pos"), side=_V("side"))), 0),
            },
            "legal_place": {
                "params": ["side"],
                "doc": "side 的全部合法落点（棋盘空格里能翻子的那些）",
                "body": POS("filter", POS("region", "board"),
                            AND(POS("==", K("piece_at", pos=_V("it")), None),
                                K("has_flip", pos=_V("it"), side=_V("side")))),
            },
            "count_side": {
                "params": ["side"],
                "doc": "side 的棋子数",
                "body": POS("count", _V("pieces"), POS("==", _V("it.side"), _V("side"))),
            },
        },
        "pieces": {
            "disc": {"labels": {"red": "●", "black": "○"}, "value": 1, "place": True,
                     "place_targets": K("legal_place", side=_V("side"))},
        },
        "setup": {
            "pieces": [
                {"id": "r_disc_1", "type": "disc", "side": "red", "position": [3, 3]},
                {"id": "b_disc_1", "type": "disc", "side": "black", "position": [4, 3]},
                {"id": "r_disc_2", "type": "disc", "side": "red", "position": [4, 4]},
                {"id": "b_disc_2", "type": "disc", "side": "black", "position": [3, 4]},
            ],
        },
        "turn": {
            "order": ["red", "black"], "first": "red", "action_points": 1,
            # 没有合法落点的一方被跳过（黑白棋标准规则）
            "skip": POS("==", POS("len", K("legal_place", side=_V("side"))), 0),
        },
        "goal": {
            "win": [{
                "id": "more_discs", "display": "终局子多者胜", "priority": 1, "for": "$side",
                "when": AND(NOT(K("can_act", side=_V("side"))),
                            NOT(K("can_act", side=_V("opponent"))),
                            POS(">", K("count_side", side=_V("side")),
                                K("count_side", side=_V("opponent")))),
            }],
            "lose": [], "draw": [],
        },
        "effects": [{
            "id": "flip_on_place", "on": "on_place",
            "do": [K("for_each",
                     list=K("flips_at", pos=_V("dest"), side=_V("side")),
                     expr=K("flip", piece=_V("it")))],
        }],
        "ai": {
            "difficulty": "medium", "human_side": "red",
            "levels": {"easy": {"depth": 1, "randomness": 0.2},
                       "medium": {"depth": 2, "randomness": 0.0},
                       "hard": {"depth": 3, "randomness": 0.0}},
            "eval": _side_value_eval(),
        },
    }


# ── 斗兽棋（interaction=move · 7×9 · 等级吃子）──────────────────────────
def doubeast_game() -> Dict[str, Any]:
    return {
        "_schema": "v4",
        "meta": {"name": "斗兽棋", "description": "走子类玩法：等级吃子，进对方兽穴或吃光对方兽王者胜",
                 "version": "4.0.0"},
        "board": {
            "size": [7, 9],
            "regions": {
                "den": {"red": {"rect": [[3, 8], [3, 8]]},
                        "black": {"rect": [[3, 0], [3, 0]]}},
                "water": {"rect": [[1, 3], [5, 3]]},
            },
        },
        "defs": {
            "add_pos": {
                "params": ["a", "b"],
                "doc": "格坐标相加",
                "body": [POS("+", _V("a.0"), _V("b.0")),
                         POS("+", _V("a.1"), _V("b.1"))],
            },
            "rank": {
                "params": ["piece"],
                "doc": "棋子等级（attrs.rank）",
                "body": _V("piece.attrs.rank"),
            },
            "can_eat": {
                "params": ["attacker", "defender"],
                "doc": "attacker 能否吃 defender（大者吃小者；鼠(1)吃象(8)，象不能吃鼠）",
                "body": LET({"a": K("rank", piece=_V("attacker")),
                             "b": K("rank", piece=_V("defender"))},
                            IF(AND(POS("==", _V("a"), 1), POS("==", _V("b"), 8)), True,
                               IF(AND(POS("==", _V("a"), 8), POS("==", _V("b"), 1)), False,
                                  POS(">", _V("a"), _V("b"))))),
            },
            "step_targets": {
                "params": ["piece"],
                "doc": "piece 的四邻可走格（空或可吃；水里只有鼠能走；不能进自己兽穴）",
                "body": POS("filter",
                            K("neighbors", pos=_V("piece.position"), mode="orth"),
                            LET({"t": K("piece_at", pos=_V("it"))},
                                IF(_V("t"),
                                   AND(POS("!=", _V("t.side"), _V("piece.side")),
                                       K("can_eat", attacker=_V("piece"), defender=_V("t")),
                                       NOT(K("in_region", pos=_V("it"), name="water"))),
                                   AND(IF(K("in_region", pos=_V("it"), name="water"),
                                          POS("==", K("rank", piece=_V("piece")), 1),
                                          True),
                                       NOT(K("in_region", pos=_V("it"), name="den",
                                             side=_V("piece.side"))))))),
            },
            "side_alive": {
                "params": ["side"],
                "doc": "side 的兽王（attrs.is_king）是否还在场",
                "body": POS("any", _V("pieces"), AND(POS("==", _V("it.side"), _V("side")),
                                                     POS("==", _V("it.attrs.is_king"), True))),
            },
        },
        "pieces": {
            "rat": {"labels": {"red": "鼠", "black": "鼠"},
                    "attrs": {"rank": 1, "is_king": True}, "value": 10,
                    "moves": [K("step_targets", piece=_V("self"))]},
            "cat": {"labels": {"red": "猫", "black": "猫"}, "attrs": {"rank": 2},
                    "value": 20, "moves": [K("step_targets", piece=_V("self"))]},
            "dog": {"labels": {"red": "狗", "black": "狗"}, "attrs": {"rank": 3},
                    "value": 30, "moves": [K("step_targets", piece=_V("self"))]},
            "wolf": {"labels": {"red": "狼", "black": "狼"}, "attrs": {"rank": 4},
                     "value": 40, "moves": [K("step_targets", piece=_V("self"))]},
            "leopard": {"labels": {"red": "豹", "black": "豹"}, "attrs": {"rank": 5},
                        "value": 50, "moves": [K("step_targets", piece=_V("self"))]},
            "elephant": {"labels": {"red": "象", "black": "象"}, "attrs": {"rank": 8},
                         "value": 80, "moves": [K("step_targets", piece=_V("self"))]},
        },
        "setup": {
            "pieces": [
                {"id": "r_rat", "type": "rat", "side": "red", "position": [0, 8]},
                {"id": "b_rat", "type": "rat", "side": "black", "position": [6, 0]},
                {"id": "r_cat", "type": "cat", "side": "red", "position": [1, 8]},
                {"id": "b_cat", "type": "cat", "side": "black", "position": [5, 0]},
                {"id": "r_dog", "type": "dog", "side": "red", "position": [2, 8]},
                {"id": "b_dog", "type": "dog", "side": "black", "position": [4, 0]},
                {"id": "r_wolf", "type": "wolf", "side": "red", "position": [4, 8]},
                {"id": "b_wolf", "type": "wolf", "side": "black", "position": [2, 0]},
                {"id": "r_leopard", "type": "leopard", "side": "red", "position": [5, 8]},
                {"id": "b_leopard", "type": "leopard", "side": "black", "position": [1, 0]},
                {"id": "r_elephant", "type": "elephant", "side": "red", "position": [6, 8]},
                {"id": "b_elephant", "type": "elephant", "side": "black", "position": [0, 0]},
            ],
        },
        "turn": {"order": ["red", "black"], "first": "red", "action_points": 1},
        "goal": {
            "win": [
                {"id": "den_reached", "display": "进入对方兽穴", "priority": 1, "for": "$side",
                 "when": POS("any", _V("pieces"),
                             AND(POS("==", _V("it.side"), _V("side")),
                                 K("in_region", pos=_V("it.position"), name="den",
                                   side=_V("opponent"))))},
                {"id": "rat_captured", "display": "吃光对方兽王", "priority": 2, "for": "$side",
                 "when": NOT(K("side_alive", side=_V("opponent")))},
            ],
            "lose": [], "draw": [],
        },
        "effects": [],
        "ai": {
            "difficulty": "medium", "human_side": "red",
            "levels": {"easy": {"depth": 2, "randomness": 0.2},
                       "medium": {"depth": 3, "randomness": 0.0},
                       "hard": {"depth": 3, "randomness": 0.0}},
            "eval": _doubeast_eval(),
        },
    }


def clone(game: Dict[str, Any]) -> Dict[str, Any]:
    return copy.deepcopy(game)


FIXTURES = {
    "gomoku": gomoku_game,
    "othello": othello_game,
    "doubeast": doubeast_game,
}
