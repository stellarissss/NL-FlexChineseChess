"""Agent 工具集：定义 + 分发。

工具描述会进入请求前缀，**改动会破坏缓存**，非必要不要动。

v3 迁移（本次例外）：新增 get_rules_section / patch_rules / compile_rules /
list_primitives / register_plugin 五个工具。工具描述变更导致的缓存 key 漂移
是 v3 迁移的可接受代价（见手册 §15.1 / §18）。

原则：所有 v3 工具只写 SSOT 一处 —— games/<game_id>/game.json（及极端兜底
games/<game_id>/plugins/**）；WRITE_DENIED_PREFIXES 边界保持不变。
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agent.validate import classify_validation_errors
from agent.workspace import Build

MAX_READ_LINES = 260
MAX_TOOL_CHARS = 12000

# 平台/门禁代码写黑名单（可读不可写）：这些文件由人工维护，Agent 改写等于
# 改裁判。历史事故（2026-11-11 /chess1）：AI 为消除校验 409（房间租约）
# 越权在 main.py 加 _auto_seat 绕过门禁，制造幽灵占座副作用。
# tools/ 不整体封锁——prompt 允许修 tools/selftest.py 的 harness 自身 bug。
WRITE_DENIED_PREFIXES = ("main.py", "run.py", "core/", "agent/")

# ── v3 常量 ──────────────────────────────────────────────────────────────
# game.json 顶层语义分区（手册 §5.2 / §17.3，Agent 按"玩家动词"定位的唯一入口）
# v4：顶层分区多了一个 defs（开放原语定义），没有 mechanisms（旧机制枚举已废弃：
# 同类能力用 defs + effects + goal 表达式写出来）。
# ENG-P0-026：补上 place_targets（v4 顶层可选落点限制分区，解析器 TOP_OPTIONAL
# 里本来就有它；C1b 实案：Agent 传 section="place_targets" 被当成未知分区）。
# 其余 v4 顶层可读分区（setup/turn/goal/effects/ai/meta/pieces/defs/board）
# 已在下表内，与 core.lang.compile 的 TOP_REQUIRED/TOP_OPTIONAL 对齐。
RULE_SECTIONS = ("board", "defs", "pieces", "setup", "turn", "goal",
                 "effects", "ai", "meta", "place_targets", "description")
# list_primitives 的过滤域（v4：只有内核算子 + 当前 defs 两族）
PRIMITIVE_DOMAINS = ("kernel", "defs")
_DOMAIN_ALIASES = {"op": "kernel", "ops": "kernel", "k": "kernel",
                   "def": "defs", "definitions": "defs"}

# 内置原语字典（手册 §6/7.4/8.3/9.2/10.2/11.2/12.3-12.4 逐条摘录）。
# 若 core.compiler 暴露 PRIMITIVE_REGISTRY / PRIMITIVES，优先读注册表；
# 否则用本字典兜底，确保"未知原语先 list_primitives 不要猜"在编译器未就绪时也可用。
_BUILTIN_PRIMITIVES: Dict[str, Dict[str, str]] = {
    "selector": {
        "sel.pieces": "按条件筛棋子：select/from/where/limit",
        "sel.cells": "按条件筛格子：select/from/where/limit",
        "sel.line": "筛共线棋子（横/竖/斜）：from/of_type/of_side/pattern/directions",
        "sel.player": "筛玩家：from/where",
    },
    "condition": {
        "cond.in_region": "{pos,region} 位置在命名区域内",
        "cond.crossed_river": "{pos?,side?} 已过河",
        "cond.same_side": "{pos?,side?} 在己方半场",
        "cond.at_row": "{pos?,value} 指定行",
        "cond.at_col": "{pos?,value} 指定列",
        "cond.is_type": "{type} 棋子类型匹配",
        "cond.is_alive": "{} 棋子存活",
        "cond.in_check": "{side} 该方被将军",
        "cond.count": "{select,op,value} 选择结果数量比较（连接选择器与胜负的桥）",
        "cond.all": "{conditions[]} 逻辑与",
        "cond.any": "{conditions[]} 逻辑或",
        "cond.not": "{conditions[]} 逻辑非",
        "cond.custom": "{plugin} 插件扩展",
    },
    "move": {
        "move.jump": "跳到相对偏移：to/block/land/sym/when（马走日）",
        "move.ray": "射线移动：dir/max/screens/land/sym/when（车走直线、炮翻山）",
        "move.forward": "按阵营方向前进：steps/when（红 y−、黑 y+）",
        "move.pattern": "自定义落点图案：offsets/sym/when",
        "move.teleport": "传送到区域内任意格：to_region/land/when",
        "move.place_empty": "落子在空格（五子棋类放置）",
    },
    "goal": {
        "goal.reach": "达成某局面即胜（id/display/priority/for/achieve/test）",
        "goal.eliminate": "消灭满足条件的棋子即胜（吃帅）",
        "goal.stalemate": "对方无合法着法（困毙）",
        "goal.survive": "坚持 N 回合/满足条件（守住）",
        "pattern.consecutive": "同色连续 N 子：length/directions（五子连珠）",
        "pattern.occupied": "占满某区域/格子集：region",
        "pattern.checkmate": "对方无合法着法且被将军：side",
        "pattern.reach_cell": "己方棋子到达指定格：select/region",
        "pattern.accumulate": "资源/计分达到阈值：var/op/value",
        "pattern.custom": "插件扩展：plugin（走 register_plugin 注册）",
    },
    "turn": {
        "turn.alternating": "轮流行动：order/first",
        "turn.action_points": "每回合行动点：per_turn/random/allow_zero",
        "turn.extra": "满足条件额外行动：when/count",
        "turn.skip": "跳过某方回合：when/side",
        "turn.order_override": "改变行动顺序：when/next",
    },
    "mech": {
        "mech.freeze": "冻结若干回合：target/turns/reason",
        "mech.ai_takeover": "AI 接管某方：side/reason",
        "mech.random_steps": "随机行动点：side/distribution/allow_zero",
        "mech.move_limit": "步数上限：side/limit/scope",
        "mech.player_control": "玩家接管：side/player",
        "mech.extra_turn": "额外回合：when/count",
        "mech.self_check_guard": "送将禁手开关：enabled",
        "mech.flying_general": "飞将（将帅照面）开关：enabled",
        "mech.invulnerable": "无敌：target/duration",
        "mech.no_capture": "禁止吃子：target/scope",
        "mech.custom": "插件扩展：plugin",
    },
    "effect": {
        "effect.on_capture": "吃子后触发",
        "effect.on_move": "移动后触发",
        "effect.on_turn_start": "回合开始触发",
        "effect.on_turn_end": "回合结束触发",
        "effect.on_check": "被将军触发",
        "effect.on_custom": "插件事件",
        "action.spawn": "生成棋子",
        "action.remove": "移除棋子",
        "action.transform": "改变棋子类型/属性",
        "action.teleport": "移动棋子到指定格",
        "action.set_var": "读写局面变量（计分/连击）",
        "action.grant_ap": "增减行动点",
        "action.apply_mech": "施加机制",
        "action.emit": "前端展示事件",
        "action.custom": "插件扩展",
    },
}

# 插件注册白名单（手册 §16.4：只增不改 + 强白名单 + 注册门禁）
ALLOWED_PLUGIN_PROVIDES = ("goal.pattern", "move", "mech", "condition",
                           "effect", "selector", "region", "action")

_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_PLUGIN_FILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.py$")
_GAME_JSON_RE = re.compile(r"^games/[^/]+/game\.json$")
_PLUGIN_REGISTRY_RE = re.compile(r"^games/[^/]+/plugins/registry\.json$")

TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出构建目录下的文件（含目录）。用于快速了解工程结构。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，默认根目录"},
                    "depth": {"type": "integer", "description": "递归深度，默认 2"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文本文件。大文件用 start/end 分页，单次最多 500 行。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start": {"type": "integer", "description": "起始行，从 1 开始"},
                    "end": {"type": "integer", "description": "结束行（含）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入（覆盖）文件。父目录自动创建。新建文件优先用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "精确替换文件中的一段文本。old_string 必须与文件内容完全一致且唯一（或用 replace_all）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "删除文件（一般不必要；保留旧文件更安全）。",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "在工程内按正则搜索文本，返回 路径:行号: 内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "description": "搜索根目录，默认 ."},
                    "glob": {"type": "string", "description": "如 *.py / *.js"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_state",
            "description": "查看当前棋种、棋盘、配置键、局面概要与已有棋种列表。传 piece_id 探测该棋子在开局下的合法走法。换子/换兵种/改名时：先传 scope=\"live\" 列出活局真实 type（支持 type 过滤），按 type 定位棋子 id，改完再用活局模式复核 type 真值——活局 type 常与 initial 配置不同。",
            "parameters": {
                "type": "object",
                "properties": {
                    "piece_id": {"type": "string", "description": "可选。探测该棋子的合法走法；scope=live 时用活局局面，否则用开局配置"},
                    "scope": {"type": "string", "enum": ["config", "live"],
                              "description": "默认 config（开局配置，向后兼容）。换子/换兵种/改名必须传 live：读当前对局真实棋子 type/name/id，而非 initial 配置"},
                    "type": {"type": "string",
                             "description": "仅 scope=live 生效。按活局真实 type 过滤（如 horse/soldier/cannon），把玩家说的兵种精确映射到棋子 id"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "patch_config",
            "description": "用 JSON Patch(RFC6902) 修改 games/<game>/configs/<name>.json，最快的改法。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "配置名，如 board / ui_config / rules"},
                    "patch": {"type": "array", "description": "[{\"op\":\"replace\",\"path\":\"/geometry/width\",\"value\":15}]"},
                },
                "required": ["name", "patch"],
            },
        },
    },
    # ── v3 工具（手册 §15）：只读语义分区 → 定点 patch SSOT → 立即编译 → finish ──
    {
        "type": "function",
        "function": {
            "name": "get_rules_section",
            "description": "只读 game.json 的一个顶层语义分区（board/defs/pieces/setup/turn/goal/effects/ai/meta/place_targets/description），返回该分区的 JSON 文本。定位玩法概念第一步：玩家动词→分区，一次读对、零绕路。省略 section 则返回全部顶层键与各分区摘要。",
            "parameters": {
                "type": "object",
                "properties": {
                    "section": {"type": "string",
                                "description": "顶层分区名：board|defs|pieces|setup|turn|goal|effects|ai|meta|place_targets|description"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "patch_rules",
            "description": "对 SSOT（games/<game>/game.json）做定点 patch，只改一处、全项目生效。path 是 game.json 内的点分路径（如 goal.win 或 pieces.horse.moves），value 是新值；首段必须是语义分区（含 defs）。改完必须立即 compile_rules()。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "点分路径，如 goal.win / pieces.horse.moves / board.size"},
                    "value": {"description": "该路径的新值（任意 JSON 值）"},
                },
                "required": ["path", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compile_rules",
            "description": "立即编译当前 game.json（结构 → 表达式/defs → 引用 → 语义全量校验）。成功返回结构化摘要；失败逐条返回 path+constraint+suggestion，按建议修正后重编。本轮改过 game.json 必须编译成功才能 finish。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "eval_rule",
            "description": "在一个局面上编译并求值任意表达式（只读、不改文件、不发布），用来核对 defs/谓词/判胜条件的真实返回值，别靠猜。典型用法：查 def 返回值 {\"expr\": {\"<def名>\": {\"s\": \"red\"}}}；查数量 {\"expr\": {\"len\": {\"<def名>\": {\"s\": \"red\"}}}}；查谓词真假 {\"expr\": {\"<def名>\": {\"pos\": [2, 2], \"s\": \"red\"}}}；模拟动作后求值 {\"expr\": {\"simulate\": [...]}}。scope=opening（默认，开局）或 live（当前活局）；bindings 可覆盖作用域变量（如 s/side/pos/dir）。**真走一步看结算**：apply_action 传一个动作（legal_actions 返回的形状，如 {\"type\":\"move\",\"piece_id\":\"r1\",\"to\":[2,1],\"side\":\"red\"}）或动作数组，在副本局面上用引擎真实 apply_action 依次执行（吃子/effects/换手/胜负结算，绝不改活局）；给了 apply_action 可省略 expr（只返回结算信息），也可同时给 expr 在结算后的局面上求值。返回 {ok, value}（带 apply_action 时另加 applied/status/current_turn/alive）或 {ok:false, error, hint}。",
            "parameters": {
                "type": "object",
                "properties": {
                    "expr": {"description": "要编译求值的表达式 JSON（与 game.json 里写的表达式同语法），如 {\"len\": {\"var\": \"pieces\"}} 或 {\"rev.legal_positions\": {\"s\": \"red\"}}。给了 apply_action 时可省略"},
                    "bindings": {"type": "object", "description": "可选。覆盖/补充根作用域变量（dict），如 {\"s\": \"red\"}、{\"pos\": [2, 2], \"dir\": [1, 0]}、{\"side\": \"black\"}"},
                    "scope": {"type": "string", "enum": ["opening", "live"], "description": "opening=开局局面（默认）；live=当前活局"},
                    "apply_action": {"description": "可选。真走一步/多步看结算：一个动作对象（legal_actions 返回的形状，如 {\"type\":\"move\",\"piece_id\":\"r1\",\"to\":[2,1],\"side\":\"red\"}）或动作数组（按顺序依次执行）。在副本局面上用引擎真实 apply_action 结算（含回合切换、effects、胜负判定），绝不改活局；某步非法/局面已结束返回 {ok:false}。给了它可省略 expr（只返回 status/current_turn/alive）；给了 expr 则在结算后的局面上求值"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_primitives",
            "description": "查原语清单，防拼写错误：列出「内核算子 + 当前 defs」。可按 domain 过滤：kernel（内核算子：参数/说明/是否写状态）| defs（当前 game.json 已定义的开放原语名/参数/doc）。未知名字先查这里，不要凭记忆猜。",
            "parameters": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string",
                               "description": "可选过滤域：kernel|defs（不填=两族都列）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "register_plugin",
            "description": "已废弃（v4 取消插件）：新能力一律写成 game.json 的 defs 开放原语。调用只会返回改用 defs 的指引，不落文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "plugin_id": {"type": "string", "description": "插件 id：小写字母开头，仅 a-z0-9_，≤40 字符"},
                    "provides": {"type": "string", "description": "扩展点：goal.pattern|move|mech|condition|effect|selector|region|action"},
                    "file": {"type": "string", "description": "插件 .py 文件名（位于 plugins/ 下，如 five_line_win.py）"},
                    "name": {"type": "string", "description": "展示名（可选）"},
                },
                "required": ["plugin_id", "provides", "file"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "validate",
            "description": "校验构建：Python 语法、引擎随机对局自检、JS 语法、HTTP 冒烟、game.json 编译门禁。返回 ok/errors。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "spawn_workers",
            "description": "多写点改造的标准工作方式：跨≥2个分区或同时动≥2类写点时，必须先派工分工（主理人只做消歧/拆分/集成/compile/finish）。并行派出多个工人写互不重叠的文件；每个任务写清目标、独占文件、影响面(impacts)、作用域(scope)与接口约定；可显式给 skill_ids，否则按任务自动附≤3个相关技能正文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "goal": {"type": "string", "description": "目标与验收点，含必要接口细节"},
                                "files": {"type": "array", "items": {"type": "string"},
                                          "description": "该工人独占的文件路径"},
                                "impacts": {"type": "string",
                                            "description": "该工人要逐条落实的影响面清单（落点→改法），一条不许漏"},
                                "context": {"type": "string", "description": "补充上下文/字段约定"},
                                "scope": {"type": "string",
                                          "description": "作用域结论（单方/双方/对方），原样传下"},
                                "skill_ids": {"type": "array", "items": {"type": "string"},
                                              "description": "显式指定该工人要附带的相关技能 id（≤3，可省略由系统匹配）"},
                            },
                            "required": ["goal", "files"],
                        },
                    }
                },
                "required": ["tasks"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "report",
            "description": "工人完成时汇报结果（主理人不要调用）。",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "交付：写入总结并发布构建（会自动刷新页面）。建议先 compile_rules() 确认语法通过；validate 结果仅供参考、不阻断交付。",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "给玩家看的一句话结果说明"},
                    "game": {"type": "string",
                             "description": "要激活的棋种 id；新建棋种时填它，改现有棋种可省略"},
                },
                "required": ["summary"],
            },
        },
    },
]


class FastPathState:
    """V3-06：本轮所有 ToolContext（主理人 + 工人）共享的快速通道资格。

    初始 eligible=True。只有「全部规则改动都是对 game.json 已有字段做值替换」
    才保持 True；任何 add 回退、整文件写、Python 写、插件注册、配置写都会
    由工具层调用 cancel_fast_path 永久取消本轮资格。
    """
    __slots__ = ("eligible", "py_written", "reason")

    def __init__(self):
        self.eligible = True
        self.py_written = False
        self.reason = ""


class ToolContext:
    def __init__(self, build: Build, game_id: str, role: str = "orchestrator",
                 allowed_files: Optional[List[str]] = None,
                 fast_state: Optional[FastPathState] = None):
        self._fast = fast_state or FastPathState()
        self.build = build
        self.game_id = game_id
        self.role = role
        self.allowed_files = [f.lstrip("/") for f in allowed_files] if allowed_files else None
        self.finished = False
        self.summary = ""
        self.target_game = ""
        self.reported = ""
        self.validation: Dict[str, Any] = {}
        self.spawn_hook: Optional[Callable] = None
        self.validate_hook: Optional[Callable] = None
        self.finish_hook: Optional[Callable] = None
        # D1：由运行时以闭包注入，返回当前活局 state（含真实 type）。工具运行在
        # orchestrator 进程、ctx 本身不持有 session，沿用 finish_hook 的注入模式。
        # 未注入时 get_state 的 live 模式退化为读 STATE_DIR/<game>/board_state.json。
        self.live_state_hook: Optional[Callable] = None
        # D4：本轮玩家指令原文，供 write_file/edit_file 判断是否为换子指令。
        self.command: str = ""
        self.notes: List[str] = []
        self.writes: int = 0
        self.reads: int = 0
        # V4.4.0 契约 §3①：本轮是否成功派工过（用于预算护栏引导派工）。
        # 只在 spawn_workers 成功派出工人后置位；不随 write_file 改变，
        # 故「写了一个文件」不会让派工提示永久消失。
        self.dispatched: bool = False
        # V4.4.2 契约 §2：本轮已派工任务的稳定签名（排序 files + goal 分区关键词），
        # 用于重复派工软提示；纯记录，不硬拦、不影响派工执行。
        self.spawned_signatures: List[str] = []
        # V4.4.2 契约 §3：同参写调用计数（key=(工具名, 键序无关 JSON args)→次数），
        # 用于重复写升级提示；与 LoopGuard 完全隔离，不进循环计数、不 abort、不阻断写。
        self.write_call_counts: Dict[str, int] = {}
        # ── v3 编译门禁状态（手册 D7/D10 / §13.1 / §14）──
        # 本轮是否动过 SSOT（game.json 或 plugins/registry.json）：脏 → finish 前必须编译成功。
        self.game_json_modified: bool = False
        self.rules_modified: bool = False
        self.last_compile_ok: Optional[bool] = None   # None=尚未编译 / True=成功 / False=失败
        self.last_compile_detail: str = ""            # 最近一次编译的摘要或错误串，供 finish 反馈

    def mark_rules_modified(self, why: str = ""):
        """标记本轮改动了规则 SSOT；同时使上一次编译结果作废。"""
        self.rules_modified = True
        if "game.json" in why:
            self.game_json_modified = True
        self.last_compile_ok = None
        self.last_compile_detail = ""

    # ── V3-06 快速通道状态（委托给本轮共享状态，工人写操作同样生效）──
    @property
    def fast_path_eligible(self) -> bool:
        return self._fast.eligible

    @fast_path_eligible.setter
    def fast_path_eligible(self, value: bool):
        self._fast.eligible = bool(value)

    @property
    def py_written(self) -> bool:
        return self._fast.py_written

    @py_written.setter
    def py_written(self, value: bool):
        self._fast.py_written = bool(value)

    def cancel_fast_path(self, why: str = ""):
        """本轮已引入新逻辑/新结构：永久取消快速通道，回退完整校验。"""
        if self._fast.eligible and why:
            self._fast.reason = why
        self._fast.eligible = False

    def guard_write(self, rel: str):
        rel = rel.lstrip("/")
        for prefix in WRITE_DENIED_PREFIXES:
            if rel == prefix.rstrip("/") or rel.startswith(prefix):
                raise PermissionError(
                    f"{rel} 属于平台/门禁核心代码，Agent 禁止改写。"
                    f"若校验报 409/need_token 等环境问题，那是校验环境而非构建缺陷，"
                    f"不要改代码绕过；请在 summary 里上报，由人工处理。")
        if self.allowed_files is not None:
            ok = any(rel == f or rel.startswith(f.rstrip("/") + "/") for f in self.allowed_files)
            if not ok:
                raise PermissionError(
                    f"该文件不在你的职责范围：{rel}。你只能写：{', '.join(self.allowed_files)}")


def is_fast_path(ctx: "ToolContext") -> bool:
    """V3-06 快速通道判定（纯函数，便于单测）。

    仅当：本轮未被任何新逻辑/新结构写操作取消资格、改过规则 SSOT、
    且本轮 compile_rules 成功、且没有 Python 写操作时返回 True。
    编译门禁（last_compile_ok is True）是安全底线，绝不能省。
    """
    return bool(
        getattr(ctx, "fast_path_eligible", False)
        and getattr(ctx, "rules_modified", False)
        and getattr(ctx, "last_compile_ok", None) is True
        and not getattr(ctx, "py_written", False)
    )


def _clip(s: str, n: int = MAX_TOOL_CHARS) -> str:
    return s if len(s) <= n else s[:n] + f"\n…（已截断，共 {len(s)} 字符）"


def _rule_path_parts(data: Dict[str, Any], dot_path: str):
    """把点分路径解析成 JSON Pointer 段列表；返回 (parts, error_str)。

    ENG-P0-026（QA-LIVE-007 C3b 实案）：defs 的键常含点（`beast.den_of`、
    `rev.legal_positions`），旧实现 naive `split(".")` 把 `defs.beast.den_of`
    拆成 defs→beast→den_of，在 defs 里找不到 `beast` 直接报 'Path not found'。
    口径：
      · 首段固定是顶层分区（RULE_SECTIONS）或 `_schema`；
      · 其余在分区内逐层下沉：当前容器是 dict 时按「键名最长前缀匹配」
        （键名整体等于剩余串，或剩余串以 `键名.` 开头）消费一段；键名本身
        含多少个点都不丢；
      · 当前容器是 list 时吃一个数字下标；
      · 键不存在时退回取首段（保留旧行为：add 会新建该字段）；
      · 也支持引号段：`defs."a.b".body`（含点/空格的键名可用引号显式圈出来）。
    """
    head = dot_path.split(".", 1)
    first = head[0]
    if first not in RULE_SECTIONS and first != "_schema":
        return None, (f"ERROR: path 首段必须是语义分区（{'|'.join(RULE_SECTIONS)}|_schema），"
                      f"收到 '{first}'。禁止在 game.json 顶层自造字段。")
    if dot_path.endswith("."):
        return None, f"ERROR: path 含空段（连续的点）: {dot_path}"
    parts = [first]
    if len(head) == 1:
        return parts, None
    rest = head[1]
    cur: Any = data.get(first)
    while rest != "":
        if rest.startswith("."):
            return None, f"ERROR: path 含空段（连续的点）: {dot_path}"
        # 引号段：defs."a.b" / defs."a.b".body
        if rest[0] in ('"', "'"):
            q = rest[0]
            end = rest.find(q, 1)
            if end < 0:
                return None, f"ERROR: path 引号未闭合: {dot_path}"
            tok = rest[1:end]
            if tok == "":
                return None, f"ERROR: path 含空段: {dot_path}"
            parts.append(tok)
            rest = rest[end + 1:]
            if rest.startswith("."):
                rest = rest[1:]
            elif rest != "":
                return None, f"ERROR: path 引号段后有多余字符: {dot_path}"
            cur = cur.get(tok) if isinstance(cur, dict) else None
            continue
        if isinstance(cur, list):
            tok, sep, tail = rest.partition(".")
            if not tok.isdigit():
                return None, (f"ERROR: path 在数组处 '{tok}' 不是下标（应为数字）: {dot_path}")
            parts.append(tok)
            idx = int(tok)
            cur = cur[idx] if 0 <= idx < len(cur) else None
            rest = tail if sep else ""
            continue
        if isinstance(cur, dict):
            # 最长前缀匹配 keys：吃下「键名整体」或「键名 + '.'」的最长键
            cand = None
            for k in cur.keys():
                ks = str(k)
                if rest == ks or rest.startswith(ks + "."):
                    if cand is None or len(ks) > len(cand):
                        cand = ks
            if cand is None:
                tok, sep, tail = rest.partition(".")
                if tok == "":
                    return None, f"ERROR: path 含空段（连续的点）: {dot_path}"
                parts.append(tok)
                cur = None
                rest = tail if sep else ""
                continue
            parts.append(cand)
            rest = rest[len(cand):]
            if rest.startswith("."):
                rest = rest[1:]
            cur = cur.get(cand)
            continue
        # 当前层是 None / 标量：剩余按字面分段，交给 apply_patch 判失败
        tok, sep, tail = rest.partition(".")
        if tok == "":
            return None, f"ERROR: path 含空段（连续的点）: {dot_path}"
        parts.append(tok)
        rest = tail if sep else ""
        cur = None
    return parts, None


def _track_rules_write(ctx: "ToolContext", rel: str):
    """任何写路径（write_file/edit_file/delete_file）碰到 SSOT 都要作废编译态。

    只认 games/<game>/game.json 与 games/<game>/plugins/registry.json 这类规则写点；
    普通配置文件（configs/*.json）不改 v3 编译门禁语义，保持 v2 兼容。
    """
    rel = (rel or "").lstrip("/")
    if rel.lower().endswith(".py"):
        ctx.py_written = True
    if _GAME_JSON_RE.match(rel):
        ctx.mark_rules_modified("game.json")
    elif _PLUGIN_REGISTRY_RE.match(rel):
        ctx.mark_rules_modified("plugins/registry.json")


def _kernel_docs() -> Dict[str, Dict[str, Any]]:
    """内核算子清单（名字/参数/说明/是否写状态）——来自内核自己的文档表。"""
    try:
        from core.lang import ops as _ops
        d = _ops.kernel_docs()
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    try:
        from core import compiler as _c
        d = _c.list_primitives()
        if isinstance(d, dict) and isinstance(d.get("kernel"), dict):
            return d["kernel"]
    except Exception:
        pass
    return {}


def _defs_catalog(ctx: "ToolContext") -> Dict[str, Dict[str, Any]]:
    """当前 game.json 里已定义的开放原语（名字 → 参数/说明）——活范例。"""
    out: Dict[str, Dict[str, Any]] = {}
    try:
        path = ctx.build.resolve(f"games/{ctx.game_id}/game.json")
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return out
    defs = data.get("defs")
    if not isinstance(defs, dict):
        return out
    for name, spec in defs.items():
        if not isinstance(spec, dict):
            out[str(name)] = {"params": [], "doc": "", "code": []}
            continue
        # code：哪些形参是「代码参数」（传表达式/谓词，求值时在其绑定下展开）。
        # list_primitives 用它给这些形参加 `*` 后缀，与 DefSpec.signature() 口径一致。
        code = spec.get("code")
        if not isinstance(code, (list, tuple)):
            code = []
        out[str(name)] = {"params": list(spec.get("params") or []),
                          "doc": str(spec.get("doc") or ""),
                          "code": [str(c) for c in code]}
    return out


def _sudden_drop_reason(old_text: str, new_text: str, command: str = "",
                        args: Dict[str, Any] | None = None) -> str:
    """game.json 整份覆盖时的"定义骤降"保护（V420 §6）。

    返回 '' 表示放行；非空串为拒绝原因。

    判定只针对"仍是同一棋种却把定义/棋子抹掉大半"的事故：
      · defs 键数或 pieces 键数相对旧内容骤降 > 50%；
      · 且棋种身份未变（meta.name / board.size 都没变、棋子词表也没整体换血）；
      · 且玩家没有明确要求精简。
    换棋种（改名 / 换尺寸 / 新棋子词表）走合法通道，不拦；新建 game 目录本就
    没有旧文件，更不拦。阈值取 0.5 只为拦"腰斩级"误删，正常增删不误报。
    """
    args = args or {}
    # 显式放行：工具参数或玩家指令明确要求精简
    if args.get("allow_defs_drop") or args.get("force"):
        return ""
    try:
        old = json.loads(old_text)
        new = json.loads(new_text)
    except Exception:
        return ""  # 解析失败交给 compile 门禁，不在这里制造误报
    if not isinstance(old, dict) or not isinstance(new, dict):
        return ""

    old_defs = old.get("defs") if isinstance(old.get("defs"), dict) else {}
    new_defs = new.get("defs") if isinstance(new.get("defs"), dict) else {}
    old_pieces = old.get("pieces") if isinstance(old.get("pieces"), dict) else {}
    new_pieces = new.get("pieces") if isinstance(new.get("pieces"), dict) else {}

    def drop(o, n):
        return (len(o) - len(n)) / len(o) if o else 0.0

    d_defs, d_pieces = drop(old_defs, new_defs), drop(old_pieces, new_pieces)
    LIMIT = 0.5
    if d_defs <= LIMIT and d_pieces <= LIMIT:
        return ""

    # —— 合法换棋种 / 整份重写通道：身份或棋子词表整体改变即放行 ——
    old_name = str((old.get("meta") or {}).get("name") or "")
    new_name = str((new.get("meta") or {}).get("name") or "")
    if old_name and new_name and old_name != new_name:
        return ""
    old_size = (old.get("board") or {}).get("size")
    new_size = (new.get("board") or {}).get("size")
    if (old_size or new_size) and old_size != new_size:
        return ""
    if old_pieces and new_pieces:
        inter = set(old_pieces) & set(new_pieces)
        # 新棋子词表几乎全是新名字 → 换棋种，不是误删
        if not inter or len(inter) / len(new_pieces) < 0.25:
            return ""
    cmd = str(command or "")
    if any(k in cmd for k in ("精简", "删减", "减少棋子", "删除棋子", "只保留", "去掉棋子")):
        return ""

    parts = []
    if d_defs > LIMIT:
        parts.append(f"defs 定义 {len(old_defs)}→{len(new_defs)}（-{d_defs:.0%}）")
    if d_pieces > LIMIT:
        parts.append(f"pieces 棋子 {len(old_pieces)}→{len(new_pieces)}（-{d_pieces:.0%}）")
    return ("写入保护：本次整份重写使 " + "、".join(parts) +
            "，疑似误删既有定义。请改用 patch_rules 定点修改或结构化 merge 保留原定义；"
            "若确为换棋种/精简，请新建 games/<game> 目录，"
            "或在 write_file 传 allow_defs_drop=true。")


# V4.4.0 契约 §2.4/§3③：需 path 的工具白名单。缺 path 时在 dispatch 入口
# 返回**可自愈** ERROR（明确告知补哪个参数、合法写点示例、重试方式），
# 绝不抛原生 KeyError，也绝不直接 args["path"] 访问。
# 该错误仍走正常 dispatch 返回路径 → 被 loop_call_key 记账（精确闸去重）；
# 写工具的 before() 按自由度契约清零重复计数，不会误触发重复闸。
_PATH_REQUIRED_TOOLS = {"read_file", "write_file", "edit_file", "delete_file", "patch_rules"}


def _missing_path_error(name: str, ctx: "ToolContext") -> str:
    """生成缺 path 的可自愈 ERROR 文案（契约要求含示例 + 重试指引）。"""
    example = f"games/{ctx.game_id}/game.json"
    if name == "patch_rules":
        # 保留 V4.3.0 既有文案要素（test_v4_context_notes 依赖逐字子串），
        # 仅在前缀补契约要求的可自愈指引，不破坏既有断言。
        return (f"ERROR: path 不能为空（缺少 path 参数）。"
                f"合法写点示例 {example}；请用正确 path 重试。"
                "必须提供点分路径（首段为语义分区），"
                '例：path="goal.win"、"defs.<名>.body"、"pieces.<类型>.place_targets"；'
                "若不确定路径先 get_rules_section 查看，或直接 write_file 重写整份 "
                f"{example}。"
                "不要重复发送空 path 调用（会被护栏短路）。")
    return (f"ERROR: {name} 缺少 path 参数（必填，当前为空或未提供）。"
            f"合法写点示例 {example}；请用正确 path 重试。")


# ── V4.4.2 契约 §2：重复派工 / 同参写调用的软提示（不 abort、不阻断）──────
# 两者都只是"追加到返回文案"的引导，绝不 return ERROR、绝不改 LoopGuard 阈值。
_WRITE_NOTICE_TOOLS = ("patch_rules", "write_file", "edit_file")
# 派工签名只取「独占文件 + goal 命中的规则分区词」，不含 goal 全文，
# 避免 LLM 措辞变化导致签名漂移（同一批文件/分区无论文案怎么写都算同一签名）。
_SPAWN_SIGNATURE_ZONES = ("board", "defs", "pieces", "setup", "goal", "turn",
                          "effects", "ai", "meta", "topology", "visual")


def _stable_args_json(args: Any) -> str:
    """键序无关的 JSON 序列化，作为「同参」判据（与 runtime.loop_call_key 同构）。"""
    try:
        return json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return repr(args)[:400]


def _spawn_signature(task: Any) -> str:
    """派工签名 = 排序后的独占文件 + goal 里命中的规则分区关键词（稳定、去重）。"""
    if not isinstance(task, dict):
        return json.dumps({"files": [], "zones": []}, sort_keys=True, ensure_ascii=False)
    files = task.get("files") or []
    if isinstance(files, str):
        files = [files]
    norm_files = sorted({str(f).strip().lstrip("/") for f in files if str(f).strip()})
    goal = str(task.get("goal") or "").lower()
    zones = sorted(z for z in _SPAWN_SIGNATURE_ZONES
                   if re.search(r"\b" + re.escape(z) + r"\b", goal))
    return json.dumps({"files": norm_files, "zones": zones},
                      sort_keys=True, ensure_ascii=False)


def _repeated_write_notice(ctx: ToolContext, name: str, args: Any) -> str:
    """同参写调用第 2 次起返回升级提示；首次返回空串；绝不 abort / 不阻断写。

    只对写工具有效；不同参数 = 不同 key 独立计数（认真细改不误伤）；
    编译成功由调用方经 _clear_write_call_counts 清零。文案无"不阻断/非错误/
    正常返回"等诱导词。
    """
    if name not in _WRITE_NOTICE_TOOLS:
        return ""
    counts = getattr(ctx, "write_call_counts", None)
    if counts is None:
        counts = {}
        ctx.write_call_counts = counts
    key = f"{name}|{_stable_args_json(args)}"
    n = int(counts.get(key, 0)) + 1
    counts[key] = n
    if n <= 1:
        return ""
    if n <= 4:
        return (f"⚠ 同一写调用（{name}）本轮已重复 {n} 次且参数完全相同，结果不会变化。"
                "请先确认上一次是否已生效，再换写点 / 换参数，或 compile_rules 验证后推进。")
    if n <= 19:
        return (f"⚠ 同一写调用（{name}）本轮已重复 {n} 次且参数完全相同，"
                "重复写同一处不会得到新结果。立即停止同参写入：先 compile_rules 确认改动，"
                "或直接 finish 交付。")
    return (f"⛔ 禁止再以相同参数重复写调用（{name}）：本轮已重复 {n} 次，结果始终不变。"
            "现在就 compile_rules 或 finish，否则本轮预算会被耗尽。")


def _clear_write_call_counts(ctx: ToolContext) -> None:
    """编译成功时清零同参写计数（契约 §3）：下一次同参写重新从第 1 次计。"""
    counts = getattr(ctx, "write_call_counts", None)
    if isinstance(counts, dict):
        counts.clear()


async def dispatch(ctx: ToolContext, name: str, args: Dict[str, Any]) -> str:
    a = args or {}
    # 契约 §2.4：必填参数前置校验 —— 在调用 _dispatch（及任何 args["path"]）
    # 之前拦截，缺 path / 空 path 一律返回可自愈 ERROR，不抛异常。
    if name in _PATH_REQUIRED_TOOLS:
        pv = a.get("path")
        if not isinstance(pv, str) or not pv.strip():
            return _missing_path_error(name, ctx)
    # V4.4.2 契约 §3：写工具同参重复软提示。非空也照常执行写操作，只追加文案。
    notice = _repeated_write_notice(ctx, name, a)
    try:
        result = _clip(await _dispatch(ctx, name, a))
    except Exception as e:
        result = f"ERROR: {type(e).__name__}: {e}"
    if notice:
        result = result + "\n\n" + notice
    return result


async def _dispatch(ctx: ToolContext, name: str, args: Dict[str, Any]) -> str:
    b = ctx.build

    if name == "list_files":
        rel = args.get("path") or ""
        depth = int(args.get("depth") or 2)
        items = b.list_dir(rel, depth)
        return "\n".join(items) or "(空)"

    if name == "read_file":
        rel = (args.get("path") or "").lstrip("/")
        if not rel:
            return _missing_path_error(name, ctx)
        p = b.resolve(rel)
        if not p.exists():
            return f"ERROR: 文件不存在: {rel}"
        ctx.reads += 1
        text = p.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        start = max(1, int(args.get("start") or 1))
        end = min(len(lines), int(args.get("end") or (start + MAX_READ_LINES - 1)))
        body = "\n".join(f"{i}\t{lines[i-1]}" for i in range(start, end + 1))
        head = f"{rel}  ({len(lines)} 行, 显示 {start}-{end})"
        return f"{head}\n{body}"

    if name == "write_file":
        rel = (args.get("path") or "").lstrip("/")
        if not rel:
            return _missing_path_error(name, ctx)
        ctx.guard_write(rel)
        content = args.get("content")
        if content is None:
            return "ERROR: content 不能为空"
        # V430 §4.5：整份覆盖 game.json 的「定义骤降」保护从硬拒绝**降级为仅告警**。
        # 工具照常落盘（自由度优先，玩家手动撤回兜底）；why 只作为告警随 OK 返回，
        # 不再 return ERROR 拒绝写，也不回滚。换棋种/精简仍走 _sudden_drop_reason 的放行判定。
        drop_warn = ""
        if _GAME_JSON_RE.match(rel):
            try:
                old_text = b.read(rel)
            except Exception:
                old_text = None  # 新文件（换棋种通道）无旧内容可比对
            if old_text is not None:
                why = _sudden_drop_reason(old_text, str(content),
                                          getattr(ctx, "command", ""), args)
                if why:
                    drop_warn = ("\n⚠【腰斩告警·不拒绝写】" + why
                                 + "（V4.3.0 自由度契约：已放行，请确认是有意精简）")
        b.write(rel, content)
        ctx.writes += 1
        ctx.cancel_fast_path(f"write_file 整文件写 {rel}")
        _track_rules_write(ctx, rel)
        return (f"OK 已写入 {rel}（{len(content)} 字符）" + drop_warn
                + _swap_engine_warning(ctx, rel))

    if name == "edit_file":
        rel = (args.get("path") or "").lstrip("/")
        if not rel:
            return _missing_path_error(name, ctx)
        ctx.guard_write(rel)
        old = args.get("old_string") or ""
        new = args.get("new_string") or ""
        if not old:
            return "ERROR: old_string 不能为空"
        p = b.resolve(rel)
        if not p.exists():
            return f"ERROR: 文件不存在: {rel}"
        text = p.read_text(encoding="utf-8", errors="replace")
        cnt = text.count(old)
        if cnt == 0:
            # 给出近似行，帮助模型自我纠正
            first = old.splitlines()[0] if old.splitlines() else old
            near = [f"{i}: {l}" for i, l in enumerate(text.splitlines(), 1) if first[:20] in l][:3]
            hint = ("\n相近位置：\n" + "\n".join(near)) if near else ""
            return f"ERROR: 未找到 old_string（{rel}）。请先 read_file 核对原文。{hint}"
        if cnt > 1 and not args.get("replace_all"):
            return f"ERROR: old_string 出现 {cnt} 次，请提供更长上下文或 replace_all=true"
        text = text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1)
        b.write(rel, text)
        ctx.writes += 1
        ctx.cancel_fast_path(f"edit_file 写 {rel}")
        _track_rules_write(ctx, rel)
        return f"OK 已修改 {rel}" + _swap_engine_warning(ctx, rel)

    if name == "delete_file":
        rel = (args.get("path") or "").lstrip("/")
        if not rel:
            return _missing_path_error(name, ctx)
        ctx.guard_write(rel)
        b.delete(rel)
        ctx.writes += 1
        ctx.cancel_fast_path(f"delete_file 写 {rel}")
        _track_rules_write(ctx, rel)
        return f"OK 已删除 {rel}"

    if name == "grep":
        pattern = args["pattern"]
        root = b.resolve(args.get("path") or "")
        glob = args.get("glob") or "*"
        rx = re.compile(pattern, re.I)
        out = []
        files = root.rglob(glob) if root.is_dir() else [root]
        for f in files:
            if not f.is_file() or any(x in f.parts for x in ("__pycache__", "runtime", "venv", ".git")):
                continue
            if f.suffix not in (".py", ".js", ".json", ".html", ".css", ".md", ".txt"):
                continue
            try:
                for i, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if rx.search(line):
                        out.append(f"{f.relative_to(b.root)}:{i}: {line.strip()[:180]}")
                        if len(out) >= 80:
                            raise StopIteration
            except StopIteration:
                break
            except Exception:
                continue
        return "\n".join(out) or "(无匹配)"

    if name == "get_state":
        from core.engine import list_games, load_engine
        info = {
            "game_id": ctx.game_id,
            "games": [g["id"] for g in list_games(b.root)],
            "configs": {k: (list(v.keys())[:12] if isinstance(v, dict) else type(v).__name__)
                        for k, v in _load_configs(b, ctx.game_id).items()},
            "points": "配置在 games/%s/configs/，初始局面在 configs/initial/board_state.json" % ctx.game_id,
        }
        scope = (args.get("scope") or "config")
        scope = "live" if scope == "live" else "config"  # 任何其它值一律向后兼容为 config
        pid = args.get("piece_id")

        # ── D1：活局模式 ──
        # 玩家说的兵种是「活局真实 type」，不是 id 名，也不是 initial 配置的 type。
        # 历史事故（b_soldier_* 的 id 叫 soldier、配置是 soldier、活局却是 horse）
        # 就是因为 AI 只看了配置。这里把活局真值暴露给 Agent。
        live_state = None
        if scope == "live":
            live_state = _read_live_state(ctx)
            if live_state is None:
                info["scope"] = "live"
                info["live_error"] = ("读不到当前活局 state（无 live_state_hook，"
                                      "且 STATE_DIR/%s/board_state.json 不存在）。"
                                      "换子前必须拿到活局真值，请勿凭 id 名或配置猜测。" % ctx.game_id)
                return json.dumps(info, ensure_ascii=False)
            info["scope"] = "live"
            info["state_source"] = live_state.get("__source", "live")
            info["current_turn"] = live_state.get("current_turn")
            info["hint"] = ("以下 pieces 是当前活局真实棋子；type 是活局真值，"
                            "可能与 initial 配置不同。按 type 定位玩家说的兵种对应的 id，"
                            "不要用 id 名/显示名/配置猜测。改完务必再用 scope=live 复核该 id 的 type。")
            want_type = (args.get("type") or "").strip()
            pieces = []
            for p in live_state.get("pieces", []):
                if not isinstance(p, dict):
                    continue
                if want_type and str(p.get("type")) != want_type:
                    continue
                pieces.append({
                    "id": p.get("id"), "type": p.get("type"), "name": p.get("name"),
                    "side": p.get("side"), "is_alive": p.get("is_alive", True),
                    "position": p.get("position"),
                })
            info["type_filter"] = want_type
            info["count"] = len(pieces)
            info["pieces"] = pieces

        # 探针：piece_id 存在时用真实引擎算合法走法。
        # config 模式用 eng.newState()（开局配置，原行为）；
        # live 模式用活局 state（改动已热并入时对活局探测才有意义）。
        if pid:
            try:
                eng = load_engine(ctx.game_id, b.root, _load_configs(b, ctx.game_id))
                if scope == "live":
                    st = live_state
                    pool = st.get("pieces", [])
                else:
                    st = eng.new_state()
                    pool = st.get("pieces", [])
                pc = next((p for p in pool if p.get("id") == pid), None)
                if not pc:
                    where = "活局" if scope == "live" else "开局"
                    info["probe_error"] = f"{where}里没有 id={pid} 的棋子，可用棋子: " + \
                        ", ".join(str(p.get("id")) for p in pool[:32])
                else:
                    acts = eng.legal_actions(st, piece_id=pid)
                    probe = {
                        "piece": pc.get("name"), "type": pc.get("type"),
                        "position": pc.get("position"),
                        "moves_count": len(acts),
                        "moves": [a.get("to") for a in acts[:60]],
                    }
                    if scope == "live":
                        probe["side"] = pc.get("side")
                        probe["is_alive"] = pc.get("is_alive", True)
                        probe["current_turn"] = st.get("current_turn")
                        if not acts and pc.get("side") != st.get("current_turn"):
                            probe["note"] = ("该棋子非当前行动方，走法为空属正常（引擎只算当前方走法）；"
                                             "要查它的走法请核对 pieces_*.json 定义，勿据此误判引擎坏掉。")
                    info["probe"] = probe
            except Exception as e:
                info["probe_error"] = f"{type(e).__name__}: {e}"
        return json.dumps(info, ensure_ascii=False)

    if name == "patch_config":
        from core.json_patch_utils import apply_patch
        cname = args["name"]
        ops = args.get("patch") or []
        path = b.root / "games" / ctx.game_id / "configs" / f"{cname}.json"
        if not path.exists():
            return f"ERROR: 配置不存在: {path.relative_to(b.root)}"
        data = json.loads(path.read_text(encoding="utf-8"))
        try:
            new_data = apply_patch(data, ops)
        except Exception as e:
            return f"ERROR: patch 失败: {e}"
        b.write(str(path.relative_to(b.root)),
                json.dumps(new_data, ensure_ascii=False, indent=2))
        ctx.writes += 1
        # 配置改动会绕过 game.json 编译门禁，必须回退完整校验。
        ctx.cancel_fast_path(f"patch_config 写 {cname}.json")
        return f"OK 已应用 {len(ops)} 条 patch 到 {cname}.json"

    if name == "get_rules_section":
        # 手册 §15.1/15.2：只读一个顶层语义分区，一次读对、零绕路。
        rel = f"games/{ctx.game_id}/game.json"
        path = b.resolve(rel)
        section = (args.get("section") or "").strip()
        if not path.exists():
            return ("ERROR: 找不到 SSOT 规则文件 games/%s/game.json。"
                    "玩法语义只有一个入口；请先用 write_file 建立该文件"
                    "（含 _schema/meta/board/pieces/setup/turn/goal/mechanisms/effects/ai）再 patch。"
                    % ctx.game_id)
        ctx.reads += 1
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            return f"ERROR: game.json 不是合法 JSON，无法读取分区: {e}"
        if not section:
            keys = list(data.keys())
            summary = {k: (f"[{type(data[k]).__name__}] " +
                           (f"{len(data[k])} 项" if isinstance(data[k], (list, dict)) else str(data[k])[:60]))
                       for k in keys}
            return ("game.json 顶层键：" + ", ".join(keys) + "\n" +
                    json.dumps(summary, ensure_ascii=False, indent=2) +
                    "\n用 get_rules_section(section=\"<分区名>\") 只读一个分区。")
        if section not in RULE_SECTIONS:
            return (f"ERROR: 未知语义分区 '{section}'。可用分区：" +
                    "|".join(RULE_SECTIONS) +
                    "。（_schema 不是玩法分区，compile_rules 会校验它）")
        if section not in data:
            if section == "place_targets":
                # 顶层 place_targets 可选（v4 常见写法是棋子级 pieces.<type>.place_targets）；
                # 给 Agent 指到真实落点，而不是一句「没有该分区」（QA-LIVE-007 建议 4）。
                per = []
                pieces = data.get("pieces") if isinstance(data.get("pieces"), dict) else {}
                for pt, pe in pieces.items():
                    if isinstance(pe, dict) and pe.get("place_targets") is not None:
                        per.append(f"pieces.{pt}.place_targets")
                msg = ("ERROR: game.json 中没有顶层 'place_targets' 分区"
                       "（顶层 place_targets 是可选的；落点限制常写在棋子级 "
                       "pieces.<type>.place_targets）。")
                if per:
                    msg += ("当前棋子级落点限制：" + ", ".join(per)
                            + "。用 patch_rules(path=\"pieces.<type>.place_targets\", value=…) "
                              "修改，或 get_rules_section(section=\"pieces\") 看整段。")
                else:
                    msg += ("当前没有任何棋子写 place_targets；要约束落点请写 "
                            "pieces.<type>.place_targets 或顶层 place_targets。")
                return msg
            return f"ERROR: game.json 中没有 '{section}' 分区。当前顶层键：" + ", ".join(data.keys())
        return (f"分区 {section}（games/{ctx.game_id}/game.json，只读）：\n" +
                json.dumps(data[section], ensure_ascii=False, indent=2))

    if name == "patch_rules":
        # 手册 §15.1/15.2：对 SSOT 定点 patch，只写一处。
        rel = f"games/{ctx.game_id}/game.json"
        ctx.guard_write(rel)   # WRITE_DENIED 边界不变；这里守的是"不写平台代码"
        dot_path = (args.get("path") or "").strip()
        if not dot_path:
            return ("ERROR: path 不能为空。必须提供点分路径（首段为语义分区），"
                    '例：path="goal.win"、"defs.<名>.body"、"pieces.<类型>.place_targets"；'
                    "若不确定路径先 get_rules_section 查看，或直接 write_file 重写整份 "
                    f"games/{ctx.game_id}/game.json。"
                    "不要重复发送空 path 调用（会被护栏短路）。")
        first = dot_path.split(".", 1)[0]
        if first not in RULE_SECTIONS and first != "_schema":
            return (f"ERROR: path 首段必须是语义分区（{'|'.join(RULE_SECTIONS)}|_schema），"
                    f"收到 '{first}'。禁止在 game.json 顶层自造字段。")
        if "value" not in args:
            return "ERROR: 缺少 value（传 null 需显式写 value:null）"
        path = b.resolve(rel)
        if not path.exists():
            return f"ERROR: 找不到 {rel}，请先 write_file 建立 SSOT。"

        from core.json_patch_utils import apply_patch
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            return f"ERROR: game.json 不是合法 JSON: {e}"
        if not isinstance(data, dict):
            return "ERROR: game.json 顶层必须是对象"
        # ENG-P0-026：按「容器 keys 最长前缀匹配」解析，含点的键名（defs 里的
        # `beast.den_of` 等）不会被 naive split 拆散。失败沿用旧文案口径。
        parts, perr = _rule_path_parts(data, dot_path)
        if perr:
            return perr
        # 段列表 → RFC6902 JSON Pointer（转义 ~ /，数组下标原样保留）
        pointer = "/" + "/".join(p.replace("~", "~0").replace("/", "~1") for p in parts)
        # V3-06：replace 成功 = 纯已有字段值替换（快速通道候选）；
        # 一旦回退到 add 就是新增字段/结构，永久取消本轮快速通道资格。
        used_add = False
        try:
            try:
                new_data = apply_patch(data, [{"op": "replace", "path": pointer, "value": args["value"]}])
            except Exception:
                used_add = True
                new_data = apply_patch(data, [{"op": "add", "path": pointer, "value": args["value"]}])
        except Exception as e:
            hint = ""
            if first == "defs" and '"' not in dot_path and "'" not in dot_path:
                hint = '；若 def 名本身含点（如 defs."名字.带点"），请用引号段写法'
            return f"ERROR: patch 失败（path={dot_path}）: {e}{hint}"
        b.write(rel, json.dumps(new_data, ensure_ascii=False, indent=2))
        ctx.writes += 1
        if used_add:
            ctx.cancel_fast_path(f"patch_rules add 新字段 {dot_path}")
        ctx.mark_rules_modified(rel)
        return (f"OK 已定点 patch {rel} 的 {dot_path}（唯一写点，SSOT）。"
                "⚠ 本轮规则已改动，必须立即 compile_rules() 成功才能 finish。")

    if name == "compile_rules":
        # 手册 D7/D10 / §13 / §14：改后立即编译，错误聚合一次返回。
        ctx.rules_modified = ctx.rules_modified or ctx.game_json_modified
        rel = f"games/{ctx.game_id}/game.json"
        path = b.resolve(rel)
        if not path.exists():
            ctx.last_compile_ok = False
            ctx.last_compile_detail = f"找不到 {rel}"
            return ("FAILED: 编译失败 —— 找不到 SSOT games/%s/game.json。"
                    "请先 write_file / patch_rules 建立规则文件。" % ctx.game_id)
        try:
            game = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            ctx.last_compile_ok = False
            ctx.last_compile_detail = f"game.json JSON 解析失败: {e}"
            return f"FAILED: 编译失败 —— game.json 不是合法 JSON: {e}"
        try:
            from core.compiler import compile_game
        except Exception as e:
            # 编译器属冻结内核（V3-01 交付）。此处如实暴露依赖缺口，不放宽门禁。
            ctx.last_compile_ok = False
            ctx.last_compile_detail = f"编译器不可用: {type(e).__name__}: {e}"
            return ("FAILED: 编译失败 —— 无法加载 core.compiler.compile_game："
                    f"{type(e).__name__}: {e}。这是平台依赖，不要改 core/；请在上报里说明。")
        try:
            result = compile_game(game, ctx.game_id)
        except Exception as e:
            ctx.last_compile_ok = False
            ctx.last_compile_detail = f"compile_game 抛异常: {type(e).__name__}: {e}"
            return ("FAILED: 编译异常（禁止 finish）: "
                    f"{type(e).__name__}: {e}。按错误修正 game.json 后重编。")
        ok = bool(getattr(result, "ok", False))
        errors = list(getattr(result, "errors", None) or [])
        warnings = list(getattr(result, "warnings", None) or [])
        _wtext = "; ".join(
            (f"[{w.get('code', 'W')}] {w.get('path', '<root>')}：{w.get('message', '')}"
             if isinstance(w, dict) else str(w))
            for w in warnings)
        ctx.last_compile_ok = ok
        if ok:
            # V4.4.2 契约 §3：编译成功清零同参写计数（认真细改每轮重新计）。
            _clear_write_call_counts(ctx)
            compiled = getattr(result, "compiled", None)
            sections: List[str] = []
            if isinstance(compiled, dict):
                sections = list((compiled.get("sections") or {}).keys())
            elif compiled is not None:
                sections = list((getattr(compiled, "sections", None) or {}).keys())
            if not sections:
                sections = ["board", "moves", "goal", "turn", "mechanisms", "effects", "ai"]
            source_hash = compiled.get("source_hash") if isinstance(compiled, dict) \
                else getattr(compiled, "source_hash", None)
            digest = {
                "ok": True, "game_id": ctx.game_id,
                "sections": sections,
                "source_hash": (str(source_hash)[:12] + "…") if source_hash else None,
                "warnings": warnings,
            }
            ctx.last_compile_detail = "编译成功"
            return ("OK 编译成功（game.json → CompiledRules，不可变产物已就绪）。\n" +
                    json.dumps(digest, ensure_ascii=False) +
                    ("\n⚠ 编译告警：" + _wtext if warnings else "") +
                    "\n现在可以 finish()。")
        # 失败：逐条返回 path + constraint + suggestion（手册 §14 错误契约）
        lines = ["FAILED: game.json 编译未通过，禁止 finish。请逐条按 suggestion 修正后重编（一次性返回全部错误）："]
        for i, err in enumerate(errors, 1):
            if isinstance(err, dict):
                code = err.get("code", "E_UNKNOWN")
                p = err.get("path", "<root>")
                cons = err.get("constraint", "")
                sug = err.get("suggestion", "")
                ex = err.get("example")
                line = (f"{i}. [{code}] path={p}\n   constraint: {cons}\n"
                        f"   suggestion: {sug}")
                if ex is not None:
                    line += f"\n   example: {json.dumps(ex, ensure_ascii=False)}"
                lines.append(line)
            else:
                lines.append(f"{i}. {err}")
        if warnings:
            lines.append("告警：" + _wtext)
        ctx.last_compile_detail = "\n".join(lines)
        return "\n".join(lines)

    if name == "eval_rule":
        # ENG-P0-026：只读求值工具（不改文件 / 不发布 / 不写笔记 / 无副作用）
        return _eval_rule(ctx, args)

    if name == "list_primitives":
        # 查字典，先查后写，不猜名字：defs（本棋种的活范例）在前，内核算子（通用语言）在后
        domain = (args.get("domain") or "").strip().lower()
        domain = _DOMAIN_ALIASES.get(domain, domain)
        if domain and domain not in PRIMITIVE_DOMAINS:
            return (f"ERROR: 未知 domain '{domain}'。可用：kernel|defs"
                    "（kernel=内核算子；defs=当前 game.json 里的开放原语定义）")
        parts = []
        if domain in ("", "defs"):
            defs = _defs_catalog(ctx)
            if defs:
                lines = [f"【当前 defs】games/{ctx.game_id}/game.json 已有的开放原语"
                         "（直接可调用，也是自己造 def 的活范例；body 见 get_rules_section(\"defs\")）"
                         "（形参后带 * = 代码参数：传表达式/谓词，求值时在其绑定下展开）"]
                for nm in sorted(defs):
                    info = defs[nm]
                    code = set(info.get("code") or [])
                    sig = ", ".join(
                        str(p) + ("*" if str(p) in code else "")
                        for p in (info.get("params") or []))
                    lines.append(f"- {nm}({sig}): {info.get('doc') or ''}")
                parts.append("\n".join(lines))
            else:
                parts.append("【当前 defs】（空：这个棋种的 game.json 还没有 defs 定义）")
        if domain in ("", "kernel"):
            kernel = _kernel_docs()
            lines = ["【内核算子】（通用语言；参数次序/说明以此为准；[写]=只能出现在 effects.do）"]
            for nm in sorted(kernel):
                d = kernel.get(nm) or {}
                sig = ", ".join(str(a) for a in (d.get("args") or []))
                mut = " [写]" if d.get("mutates") else ""
                lines.append(f"- {nm}({sig}){mut}: {d.get('doc') or ''}")
            if not kernel:
                lines.append("（内核文档不可用）")
            parts.append("\n".join(lines))
        return "\n\n".join(parts)

    if name == "register_plugin":
        # v4：插件机制已被「defs 开放原语」取代（任何能力都写成 game.json 里的
        # 表达式定义，不再需要往内核里塞 Python 钩子）。这里保留工具名只为给出
        # 明确指引，不再落任何文件。
        return ("ERROR: v4 已取消插件：任何新能力都写成 game.json 的 defs 开放原语"
                "（{\"名字\": {\"params\": [...], \"doc\": \"...\", \"body\": 表达式}}），"
                "再在规则分区用 {\"名字\": 参数} 调用。先 list_primitives('defs') 看现有 defs，"
                "缺什么就用内核算子拼一个，然后 compile_rules()。若内核算子确实表达不了，"
                "把缺口写进 summary 交给开发者补内核。")
    if name == "register_plugin_legacy_removed":
        pid = (args.get("plugin_id") or "").strip()
        provides = (args.get("provides") or "").strip()
        file_name = (args.get("file") or "").strip()
        pname = (args.get("name") or "").strip()
        if not _PLUGIN_ID_RE.match(pid):
            return "ERROR: plugin_id 非法（需小写字母开头，仅 a-z0-9_，2~40 字符）"
        if provides not in ALLOWED_PLUGIN_PROVIDES:
            return ("ERROR: provides 不在白名单。可用：" +
                    "|".join(ALLOWED_PLUGIN_PROVIDES))
        if not _PLUGIN_FILE_RE.match(file_name) or ".." in file_name:
            return "ERROR: file 必须是 plugins/ 下的简单 .py 文件名（不含路径/..）"
        # ── 真相源对齐（B2 修复）──────────────────────────────────────────
        # 编译器 stages._walk_refs / stage3_references 校验 plugin:<id> 时读的是
        # game.json 顶层 plugins_registry；而 plugins/registry.json 只被本工具读写。
        # 两处若不同步，注册成功后 game.json 里的 plugin:<id> 引用仍报
        # E_PLUGIN_NOT_REGISTERED（QA 实测 B2）。
        # compile_game(game, game_id) 是冻结 API，CompileContext 只持有 game dict、
        # 无 build 根，编译器无法自行读 registry.json；故在工具侧「一次注册、两处
        # 落盘」：registry.json 保留插件元数据（provides/file/name），game.json 顶层
        # plugins_registry 作为编译器唯一真相源（SSOT）。
        # 注意：这是工具级 patch（b.write），不是直接改出厂 game.json 文件。
        # 先读并校验 game.json（写 registry.json 之前），避免解析失败造成半写。
        game_rel = f"games/{ctx.game_id}/game.json"
        ctx.guard_write(game_rel)   # 与 patch_rules 同一写边界；仅规则写点放行
        game_path = b.resolve(game_rel)
        if not game_path.exists():
            return f"ERROR: 找不到 SSOT {game_rel}，无法同步 plugins_registry。"
        try:
            game_data = json.loads(game_path.read_text(encoding="utf-8"))
        except Exception as e:
            return f"ERROR: game.json 解析失败，无法同步 plugins_registry: {e}"
        if not isinstance(game_data, dict):
            return "ERROR: game.json 顶层必须是对象，无法同步 plugins_registry"
        reg_ids = game_data.get("plugins_registry")
        if reg_ids is None:
            reg_ids = []
        if not isinstance(reg_ids, list) or any(not isinstance(x, str) for x in reg_ids):
            return "ERROR: game.json 顶层 plugins_registry 必须是字符串数组"
        # ── 真相源对齐结束 ────────────────────────────────────────────────

        rel = f"games/{ctx.game_id}/plugins/registry.json"
        ctx.guard_write(rel)   # 仅放行 games/<game>/plugins/**，平台代码仍不可写
        path = b.resolve(rel)
        if path.exists():
            try:
                registry = json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:
                return f"ERROR: registry.json 解析失败: {e}"
        else:
            registry = {}
        plugins = registry.setdefault("plugins", {})
        if not isinstance(plugins, dict):
            return "ERROR: registry.json 的 plugins 字段必须是对象"
        if pid in plugins:
            return f"ERROR: 插件 {pid} 已注册；注册门禁不允许覆盖（只增不改）。"
        plugins[pid] = {
            "id": pid, "provides": provides, "file": file_name,
            "name": pname or pid,
        }
        # 只增去重：幂等补齐 game.json 顶层 plugins_registry（编译器读取处）
        if pid not in reg_ids:
            reg_ids.append(pid)
        game_data["plugins_registry"] = reg_ids
        b.write(rel, json.dumps(registry, ensure_ascii=False, indent=2))
        b.write(game_rel, json.dumps(game_data, ensure_ascii=False, indent=2))
        ctx.writes += 2   # 一次注册落两处：registry.json + game.json
        ctx.cancel_fast_path("register_plugin 新增插件/机制")
        ctx.mark_rules_modified(game_rel)   # 两处均为规则写点；game.json 变更触发重编门禁
        return (f"OK 已在 games/{ctx.game_id}/plugins/registry.json 注册插件 {pid}"
                f"（provides={provides}, file={file_name}），并同步写入同目录 game.json "
                f"顶层 plugins_registry（编译器读取处，当前 {len(reg_ids)} 项）。"
                "请在 game.json 以 plugin:<id> 引用，并 compile_rules() 验证；"
                "插件 .py 请用 write_file 写入 games/%s/plugins/。" % ctx.game_id)

    if name == "validate":
        if not ctx.validate_hook:
            return "ERROR: 当前上下文不支持校验"
        res = await ctx.validate_hook()
        ctx.validation = res
        ws = res.get("warnings") or []
        if res.get("ok"):
            msg = f"OK 校验通过（{res.get('ms')}ms）{json.dumps(res.get('stats') or {}, ensure_ascii=False)}"
            if ws:
                msg += ("\n⚠ 校验告警（供参考，可自行判断是否修正）：\n"
                        + "\n".join(f"- {w}" for w in ws))
            return msg
        env_errs, build_errs = classify_validation_errors(res.get("errors") or [])
        if env_errs and not build_errs:
            # 环境/门禁错误不是构建缺陷：明确告诉 Agent 别再改平台代码，
            # 否则它会去改 main.py/core 试图「修好」校验（历史实案）。
            return ("FAILED: 校验未通过，但全部是**环境/门禁类错误**（非构建缺陷）：\n"
                    + "\n".join(f"- {e}" for e in env_errs)
                    + "\n不要为此修改 main.py / core/ / 房间门禁代码——平台已隔离校验子进程。"
                      "这类问题由人工处理；此处仅注入供参考，不阻断 finish / 发布。")
        msg = "FAILED: 校验未通过（结果仅注入供参考，不阻断 finish / 发布）：\n"
        msg += "\n".join(f"- {e}" for e in res.get("errors") or [])
        if ws:
            msg += "\n另有告警：\n" + "\n".join(f"- {w}" for w in ws)
        return msg

    if name == "spawn_workers":
        if ctx.role != "orchestrator" or not ctx.spawn_hook:
            return "ERROR: 工人不能再派工人"
        tasks = args.get("tasks") or []
        if not tasks:
            return "ERROR: tasks 为空"
        # V4.4.2 契约 §2：重复派工软提示。在 spawn_hook 之前按稳定签名比对，
        # 命中只追加醒目文案；仍照常执行 spawn_hook、仍置 dispatched=True（不硬拦）。
        seen = getattr(ctx, "spawned_signatures", None)
        if seen is None:
            seen = []
            ctx.spawned_signatures = seen
        dup_hit = False
        for task in tasks:
            sig = _spawn_signature(task)
            if sig in seen:
                dup_hit = True
            if sig not in seen:
                seen.append(sig)   # 首次与重复都入列，幂等去重
        results = await ctx.spawn_hook(tasks)
        # V4.4.0 契约 §3①：只要成功派出工人（hook 已执行）就置位。
        # 预算护栏据此判断「本轮已派工」，不再因写了文件就永久消失。
        ctx.dispatched = True
        out = json.dumps(results, ensure_ascii=False)
        if dup_hit:
            out += ("\n\n⚠ 本轮已派过相同文件/分区的工人，重复派工会互相覆盖；"
                    "请直接集成已有工人产出，若确需重派请说明与上一轮差异。")
        return out

    if name == "report":
        ctx.reported = args.get("summary") or ""
        return "OK 已汇报"

    if name == "finish":
        if ctx.role != "orchestrator":
            return "ERROR: 只有主理人可以发布"
        # ── v3 硬门禁（手册 D7/D10 / §13.1 / §20 A6）：改过 SSOT 必须编译成功；失败不发布 ──
        # 失败即返工：不置 finished、不进 publish，把结构化错误原样推回 Agent。
        if ctx.last_compile_ok is False:
            # 只要本轮出现过编译失败就一律拦（即使用 worker 等非本 ctx 路径改了 game.json，
            # 或 compile_rules 在空 ctx 上直接失败）——"失败不进入发布"是硬要求。
            return ("FAILED: 最近一次 compile_rules 失败，禁止 finish。\n"
                    + (ctx.last_compile_detail or "请调用 compile_rules() 查看逐条错误") +
                    "\n按 path+constraint+suggestion 修正后重编，成功才能 finish。")
        if ctx.rules_modified and ctx.last_compile_ok is not True:
            # 改过 SSOT 但从没成功编译过（last_compile_ok is None）→ 先编译。
            return ("FAILED: 本轮改过 game.json（或插件注册表），但还没有 compile_rules 成功。"
                    "请先调用 compile_rules()；编译通过后再 finish。")
        ctx.summary = args.get("summary") or ""
        ctx.target_game = (args.get("game") or "").strip()
        if ctx.target_game and ctx.target_game != ctx.game_id:
            # 换棋种是全新规则面：即便本轮 patch 全是 replace，也必须全量校验。
            ctx.cancel_fast_path("finish 切换棋种")
        ctx.finished = True
        if ctx.finish_hook:
            msg = await ctx.finish_hook()
            return msg
        return "OK 已提交"

    return f"ERROR: 未知工具 {name}"


# D4：换子类指令关键词；命中且写引擎文件时给强 warn（不硬禁，守自由度契约）。
_SWAP_COMMAND_RE = re.compile(
    r"换兵种|换成|换子|改成.{0,4}(马|炮|車|车|象|相|士|仕|兵|卒|将|帅|将|horse|cannon|chariot|elephant)|"
    r"(马|炮|車|车|象|相|士|仕|兵|卒|将|帅)改成|把.{0,8}(换|改).{0,4}(棋|兵|子)|"
    r"改名|换个?兵"
)
# 引擎文件：games/<game>/(engine|rule_engine|mechanism_engine).py
_ENGINE_FILE_RE = re.compile(r"^games/[^/]+/(engine|rule_engine|mechanism_engine)\.py$")


def _swap_engine_warning(ctx: "ToolContext", rel: str) -> str:
    """D4：换子指令写引擎文件时返回强 warn 文案；否则返回空串。

    只提示、不拦截 —— 用户铁律：不能因防错把 Agent 改引擎的能力硬禁死
    （无限制棋局）。唯一合法例外是目标兵种在 pieces_*.json 无走法定义。
    """
    command = getattr(ctx, "command", "") or ""
    if not (_SWAP_COMMAND_RE.search(command) and _ENGINE_FILE_RE.match(rel)):
        return ""
    return (
        "\n⚠【强提醒·换子不得擅改引擎】本轮是换子/改名类指令，而你要写的是引擎文件 "
        f"{rel}。目标兵种只要在 pieces_<side>.json 已有走法定义，换子就应只改 "
        "initial/board_state.json 的 type/name（+ pieces_*.json 缺则补）——写引擎属于"
        "扩大作用域，历史事故里 AI 探测受挫就误改过 engine.py。除非该兵种在 "
        "pieces_*.json 完全没有走法定义、必须新增引擎分支，否则请撤销这次写入。工具"
        "未硬拦（自由度契约），若确需改引擎，必须在 summary/report 里说明为何配置"
        "表达不了、新增了哪个分支。"
    )


# ── eval_rule：Agent 只读自测（ENG-P0-026）────────────────────────────────
# 2026-12 事故（QA-LIVE-007 C2/C2b）：Agent 写完 defs 无法在写完后立刻求值验证，
# 只能靠猜；rev.flips 三处写错（ray 含起点 / take_while 谓词反向 / index 越界）
# → rev.legal_positions 恒空 → goal.when 首手即成立，被拦后反而把 place_targets
# 退化成「全盘空格」。本工具复用内核真实求值路径（core.lang.expr.compile_expr
# + engine._make_runtime/_root），让 Agent 在写完后直接看 def 返回值。
EVAL_RULE_TIMEOUT = 2.0          # 单次求值墙钟保护（防大计算卡住调用方）
EVAL_RULE_BUDGET = 20000         # 内核 charge 预算（与超时互补）
EVAL_RULE_MAX_CHARS = 2000       # 返回 JSON 截断上限


def _eval_rule_json(payload: Dict[str, Any]) -> str:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text) > EVAL_RULE_MAX_CHARS:
        text = text[:EVAL_RULE_MAX_CHARS] + "…"
    return text


def _eval_rule(ctx: "ToolContext", args: Dict[str, Any]) -> str:
    """在开局（scope=opening，默认）或活局（scope=live）局面上编译并求值一段表达式。

    参数：
      expr         任意 JSON 表达式（与 game.json 里 defs/规则同语法）
      bindings     可选 dict：覆盖/补充根作用域变量（side/actor/pos/dir/s…）
      scope        opening | live
      apply_action 可选（ENG-P0-034 V4.1.2）：一个动作对象（legal_actions 的形状）或
                   动作数组，在**副本**局面上用引擎真实 apply_action 依次执行（吃子 /
                   effects / 换手 / 胜负结算）；给了它可省略 expr（只返回结算），也可同时
                   给 expr 在结算后的局面上求值。绝不改活局。
    返回：
      成功 {"ok": true, "scope": …, "side": …, "value": …}；带 apply_action 时另加
           "applied" / "status" / "current_turn" / "alive"
      失败 {"ok": false, "error": "<文本>", "hint": "<怎么修>"}
    只读：不写文件、不改 ctx 门禁态（writes/compile 状态都不动）、不发布、不写笔记。
    """
    import copy as _copy
    import threading

    has_apply = args.get("apply_action") is not None
    has_expr_key = "expr" in args
    if not has_expr_key and not has_apply:
        return _eval_rule_json({
            "ok": False, "error": "缺少 expr（要编译求值的表达式 JSON）",
            "hint": '例如 {"expr": {"len": {"var": "pieces"}}} 或 '
                    '{"expr": {"<你的 def 名>": {"s": "red"}}}；'
                    '要真走一步看结算用 {"apply_action": <动作>}（可省 expr）',
        })
    expr = args.get("expr")
    bind = args.get("bindings")
    if bind is None:
        bind = {}
    if not isinstance(bind, dict):
        return _eval_rule_json({
            "ok": False, "error": "bindings 必须是对象（变量名 → 值）",
            "hint": '例如 {"s": "red"} 或 {"pos": [2, 2], "dir": [1, 0]}',
        })
    scope = str(args.get("scope") or "opening").strip().lower()
    if scope not in ("opening", "live"):
        return _eval_rule_json({
            "ok": False, "error": f"scope 只能是 opening 或 live，收到 {scope!r}",
            "hint": '默认用 scope="opening"（开局局面）；查当前对局用 scope="live"',
        })
    b = ctx.build
    rel = f"games/{ctx.game_id}/game.json"
    path = b.resolve(rel)
    if not path.exists():
        return _eval_rule_json({
            "ok": False, "error": f"找不到 {rel}",
            "hint": "先用 write_file / patch_rules 建立 game.json",
        })
    try:
        game = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return _eval_rule_json({
            "ok": False, "error": f"game.json 不是合法 JSON: {e}",
            "hint": "先修好 JSON（compile_rules 会逐条报错）",
        })
    try:
        from core.lang.engine import RulesEngine
    except Exception as e:                        # 平台依赖缺口，如实暴露
        return _eval_rule_json({
            "ok": False, "error": f"无法加载内核引擎: {type(e).__name__}: {e}",
            "hint": "这是平台依赖，不要改 core/；请上报",
        })
    try:
        eng = RulesEngine({}, game=game, game_id=ctx.game_id)
    except Exception as e:
        return _eval_rule_json({
            "ok": False,
            "error": "game.json 编译失败，无法求值：" + str(e)[:600],
            "hint": "先用 compile_rules() 看逐条 path+constraint+suggestion，修好后再求值",
        })
    if scope == "live":
        st = _read_live_state(ctx)
        if st is None:
            return _eval_rule_json({
                "ok": False,
                "error": "读不到当前活局 state（无 live_state_hook 且无 board_state.json）",
                "hint": '改用 scope="opening" 在开局局面上求值',
            })
        if isinstance(st, dict) and "__source" in st:
            st = dict(st)
            st.pop("__source", None)
    else:
        try:
            st = eng.new_state()
        except Exception as e:
            return _eval_rule_json({
                "ok": False, "error": f"new_state() 失败: {type(e).__name__}: {e}",
                "hint": "先修好 setup / turn，让开局能构造出来",
            })

    # ── ENG-P0-034（V4.1.2）：apply_action 在副本局面上「真走一步/多步」─────────
    # 只读承诺不变：先 deepcopy 再 apply —— 引擎的 apply_action 会就地改 state
    # （吃子 / effects / 换手 / 胜负结算），绝不能碰活局（session.state / board_state.json）
    # 也不能碰 opening 的 new_state() 结果（只读工具不得留下副作用）。
    applied = 0
    n_actions = 0
    stopped_early = False
    actions_in: List[Dict[str, Any]] = []
    if has_apply:
        raw_apply = args.get("apply_action")
        if isinstance(raw_apply, dict):
            actions_in = [raw_apply]
        elif isinstance(raw_apply, list):
            actions_in = list(raw_apply)
        else:
            return _eval_rule_json({
                "ok": False,
                "error": "apply_action 必须是动作对象或动作数组"
                         "（动作形状 = legal_actions 返回的元素）",
                "hint": '例如 {"apply_action": {"type": "move", "piece_id": "r1", '
                        '"to": [2, 1], "side": "red"}} 或 '
                        '{"apply_action": [动作1, 动作2]}',
            })
        if not actions_in:
            return _eval_rule_json({
                "ok": False, "error": "apply_action 不能是空数组",
                "hint": "传至少一个动作；只想求值表达式就别给 apply_action",
            })
        if any(not isinstance(x, dict) for x in actions_in):
            return _eval_rule_json({
                "ok": False,
                "error": "apply_action 数组里每个元素都必须是动作对象（dict）",
                "hint": "动作形状照抄 legal_actions 返回的元素（type/piece_id/to/side）",
            })
        n_actions = len(actions_in)
        st = _copy.deepcopy(st)          # 副本：活局 / 开局 state 原样不动
        for idx, act in enumerate(actions_in):
            gs_now = st.get("game_status") if isinstance(st, dict) else None
            if isinstance(gs_now, dict) and gs_now.get("state") == "ended":
                if idx == 0:
                    return _eval_rule_json({
                        "ok": False,
                        "error": "动作非法/游戏已结束: 当前局面 game_status.state=ended，"
                                 "不能再执行动作（winner=%r, win_condition=%r）"
                                 % (gs_now.get("winner"), gs_now.get("win_condition")),
                        "hint": '要换到新开局用 scope="opening"；要看当前局面先去掉 apply_action '
                                "只求值表达式；要回到开局请 undo / restart",
                        "applied": applied,
                    })
                stopped_early = True
                break
            a = dict(act)
            try:
                eng.apply_action(st, a)
            except Exception as e:
                return _eval_rule_json({
                    "ok": False,
                    "error": "动作非法/游戏已结束: 第 %d 步 %s → %s: %s" % (
                        idx + 1,
                        json.dumps(a, ensure_ascii=False, default=str)[:160],
                        type(e).__name__, e),
                    "hint": "先 eval_rule 查 legal_actions(side) 取合法动作再试"
                            "（动作形状照抄返回的数组元素）；每步的 side 必须等于当前回合方，"
                            "且不能给已结束的局面传动作",
                    "step": idx + 1,
                    "action": a,
                    "applied": applied,
                })
            applied += 1

    # 是否还要对表达式求值：给了 apply_action 且 expr 省略 / 为 null → 只返回结算信息
    do_eval = has_expr_key if not has_apply else (has_expr_key and expr is not None)

    # side / actor：在（可能已被 apply_action 推进过的）局面上取；bindings 仍可覆盖
    side = bind.get("side") if isinstance(bind.get("side"), str) else st.get("current_turn")
    actor = bind.get("actor") if isinstance(bind.get("actor"), str) else side

    def _apply_payload_fields(out: Dict[str, Any]) -> Dict[str, Any]:
        """apply_action 成功时附加的结算字段（status / current_turn / alive）。"""
        cur_status = st.get("game_status") if isinstance(st, dict) else None
        alive: Dict[str, int] = {}
        for p in (st.get("pieces") or []) if isinstance(st, dict) else []:
            if isinstance(p, dict) and p.get("is_alive", True):
                sd = p.get("side")
                alive[sd] = alive.get(sd, 0) + 1
        out["applied"] = applied
        out["status"] = cur_status
        out["current_turn"] = st.get("current_turn") if isinstance(st, dict) else None
        out["alive"] = alive
        if stopped_early:
            out["stopped"] = True
            out["remaining"] = n_actions - applied
            out["note"] = "中途 game_status.state=ended，后续动作已停止执行"
        return out

    if not do_eval:
        # 只返回结算信息（没给 expr）：不编译不求值，只看走完这一步/多步后的结算
        payload: Dict[str, Any] = {"ok": True, "scope": scope, "side": side}
        _apply_payload_fields(payload)
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > EVAL_RULE_MAX_CHARS:
            compact = {"ok": True, "scope": scope, "side": side, "truncated": True,
                       "applied": applied,
                       "status_state": (st.get("game_status") or {}).get("state")
                       if isinstance(st.get("game_status"), dict) else st.get("game_status"),
                       "status_winner": (st.get("game_status") or {}).get("winner")
                       if isinstance(st.get("game_status"), dict) else None,
                       "current_turn": st.get("current_turn") if isinstance(st, dict) else None,
                       "hint": f"结算信息超过 {EVAL_RULE_MAX_CHARS} 字已截断"}
            text = json.dumps(compact, ensure_ascii=False, default=str)
        return text

    # 编译：走内核同一条 compile_expr（mode=read：禁止状态写、禁止调会写状态的 def）
    from core.lang.expr import ExprCtx, compile_expr
    from core.lang.runtime import BudgetExceeded, LangError
    errs: List[Any] = []
    extra_names = tuple(str(k) for k in bind.keys())
    try:
        ec = ExprCtx(errs, eng.rules.defs, mode="read", locals_=extra_names)
        node = compile_expr(expr, ec, "$eval")
    except Exception as e:
        return _eval_rule_json({
            "ok": False, "error": f"表达式编译异常: {type(e).__name__}: {e}",
            "hint": "表达式必须是合法 JSON 表达式（单键对象=调用；字面量/数组=自身）",
        })
    if errs:
        e0 = errs[0] if isinstance(errs[0], dict) else {}
        code = e0.get("code") or "E_EXPR"
        where = e0.get("path") or "$eval"
        cons = e0.get("constraint") or str(errs[0])
        return _eval_rule_json({
            "ok": False,
            "error": f"[{code}] {where}: {cons}",
            "hint": e0.get("suggestion") or "按错误提示修正表达式或 defs（先 list_primitives 查名字）",
            "error_count": len(errs),
        })

    box: Dict[str, Any] = {}

    def _target():
        try:
            rt = eng._make_runtime(st, budget=EVAL_RULE_BUDGET)
            env = eng._root(rt, st, side=side, actor=actor, bind=bind)
            box["value"] = node(env)
        except BaseException as e:               # noqa: BLE001 - 错误带回主线程
            box["error"] = e

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(EVAL_RULE_TIMEOUT)
    if t.is_alive():
        return _eval_rule_json({
            "ok": False,
            "error": f"求值超过 {EVAL_RULE_TIMEOUT:g}s 被中止等待（表达式计算量过大）",
            "hint": '先缩小范围：先求 {"len": …} 或只对单个 pos 求值，别对全量列表做嵌套扫描',
        })
    if "error" in box:
        e = box["error"]
        if isinstance(e, BudgetExceeded):
            return _eval_rule_json({
                "ok": False, "error": "求值预算耗尽（表达式计算量过大）",
                "hint": '先缩小范围求值（如只算 {"len": …} 或单个 pos）',
            })
        if isinstance(e, LangError):
            return _eval_rule_json({
                "ok": False, "error": f"LangError: {e}",
                "hint": "表达式结构合法但运行期语义/类型错误：列表要计数先写 {\"len\": …}，"
                        "拼接用 concat/cat，数值比较只接数字/null/bool",
            })
        return _eval_rule_json({
            "ok": False, "error": f"{type(e).__name__}: {e}",
            "hint": "表达式运行期异常：检查 var 是否绑到预期值、算子实参类型是否匹配",
        })

    value = box.get("value")
    try:
        vtext = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        vtext = repr(value)
    payload: Dict[str, Any] = {"ok": True, "scope": scope, "side": side}
    if has_apply:
        _apply_payload_fields(payload)
    payload["value"] = value
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text) > EVAL_RULE_MAX_CHARS:
        payload = {
            "ok": True, "scope": scope, "side": side, "truncated": True,
            "value_chars": len(vtext),
            "value_preview": vtext[:max(200, EVAL_RULE_MAX_CHARS - 220)] + "…",
            "hint": f"结果超过 {EVAL_RULE_MAX_CHARS} 字已截断；要个数请用 {{\"len\": …}}",
        }
        if has_apply:
            _apply_payload_fields(payload)
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > EVAL_RULE_MAX_CHARS:      # 极端：status 本身很长
            text = text[:EVAL_RULE_MAX_CHARS] + "…"
    return text


def _read_live_state(ctx: "ToolContext") -> Optional[Dict[str, Any]]:
    """读取当前对局的**真实** state（含活局 type/name/id）。

    两条途径，按优先级：
      1. ctx.live_state_hook —— 运行时以闭包注入的 session.state（最权威，
         与前端/裁判同一份内存对象附近）。沿用 finish_hook 的注入模式。
      2. 磁盘权威状态 STATE_DIR/<game>/board_state.json —— hook 未注入时
         （如独立脚本、工具直接调用）的兜底。
    取不到返回 None，绝不用 new_state()/配置冒充活局 —— 那是本次事故的根因。
    """
    hook = getattr(ctx, "live_state_hook", None)
    if callable(hook):
        try:
            st = hook()
            if isinstance(st, dict) and st.get("pieces"):
                st = copy.deepcopy(st)
                st["__source"] = "session.state"
                return st
        except Exception:
            pass
    try:
        from core import paths
        p = paths.STATE_DIR / ctx.game_id / "board_state.json"
        if p.exists():
            st = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(st, dict) and st.get("pieces"):
                st["__source"] = str(p)
                return st
    except Exception:
        pass
    return None


def _load_configs(b: Build, game_id: str) -> Dict[str, Any]:
    out = {}
    d = b.root / "games" / game_id / "configs"
    if d.is_dir():
        for p in d.glob("*.json"):
            try:
                out[p.stem] = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                out[p.stem] = {}
    init = d / "initial" / "board_state.json"
    if init.exists():
        try:
            out["initial_board_state"] = json.loads(init.read_text(encoding="utf-8"))
        except Exception:
            pass
    return out
