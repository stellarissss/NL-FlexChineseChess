"""Agent 工具集：定义 + 分发。

工具描述会进入请求前缀，**改动会破坏缓存**，非必要不要动。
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
    {
        "type": "function",
        "function": {
            "name": "validate",
            "description": "校验构建：Python 语法、引擎随机对局自检、JS 语法、HTTP 冒烟。返回 ok/errors。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "spawn_workers",
            "description": "并行派出多个工人同时写互不重叠的文件，显著提速。每个任务要写清目标、负责文件、接口约定。",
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
            "description": "交付：写入总结并发布构建（会自动刷新页面）。必须已 validate 通过。",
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


class ToolContext:
    def __init__(self, build: Build, game_id: str, role: str = "orchestrator",
                 allowed_files: Optional[List[str]] = None):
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


def _clip(s: str, n: int = MAX_TOOL_CHARS) -> str:
    return s if len(s) <= n else s[:n] + f"\n…（已截断，共 {len(s)} 字符）"


async def dispatch(ctx: ToolContext, name: str, args: Dict[str, Any]) -> str:
    try:
        return _clip(await _dispatch(ctx, name, args or {}))
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"


async def _dispatch(ctx: ToolContext, name: str, args: Dict[str, Any]) -> str:
    b = ctx.build

    if name == "list_files":
        rel = args.get("path") or ""
        depth = int(args.get("depth") or 2)
        items = b.list_dir(rel, depth)
        return "\n".join(items) or "(空)"

    if name == "read_file":
        rel = args["path"].lstrip("/")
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
        rel = args["path"].lstrip("/")
        ctx.guard_write(rel)
        content = args.get("content")
        if content is None:
            return "ERROR: content 不能为空"
        b.write(rel, content)
        ctx.writes += 1
        return f"OK 已写入 {rel}（{len(content)} 字符）" + _swap_engine_warning(ctx, rel)

    if name == "edit_file":
        rel = args["path"].lstrip("/")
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
        return f"OK 已修改 {rel}" + _swap_engine_warning(ctx, rel)

    if name == "delete_file":
        rel = args["path"].lstrip("/")
        ctx.guard_write(rel)
        b.delete(rel)
        ctx.writes += 1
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
        return f"OK 已应用 {len(ops)} 条 patch 到 {cname}.json"

    if name == "validate":
        if not ctx.validate_hook:
            return "ERROR: 当前上下文不支持校验"
        res = await ctx.validate_hook()
        ctx.validation = res
        ws = res.get("warnings") or []
        if res.get("ok"):
            msg = f"OK 校验通过（{res.get('ms')}ms）{json.dumps(res.get('stats') or {}, ensure_ascii=False)}"
            if ws:
                msg += ("\n⚠ 校验告警（必须逐条核实，确认与本次改动无关或确为有意设计"
                        "才可继续 finish）：\n" + "\n".join(f"- {w}" for w in ws))
            return msg
        env_errs, build_errs = classify_validation_errors(res.get("errors") or [])
        if env_errs and not build_errs:
            # 环境/门禁错误不是构建缺陷：明确告诉 Agent 别再改平台代码，
            # 否则它会去改 main.py/core 试图「修好」校验（历史实案）。
            return ("FAILED: 校验未通过，但全部是**环境/门禁类错误**（非构建缺陷）：\n"
                    + "\n".join(f"- {e}" for e in env_errs)
                    + "\n不要为此修改 main.py / core/ / 房间门禁代码——平台已隔离校验子进程。"
                      "这类问题由人工处理；请核实其余构建项，不要反复改代码试图消除它。")
        msg = "FAILED: 校验未通过，禁止 finish，先按下面逐条修好再重新 validate：\n"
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
        results = await ctx.spawn_hook(tasks)
        return json.dumps(results, ensure_ascii=False)

    if name == "report":
        ctx.reported = args.get("summary") or ""
        return "OK 已汇报"

    if name == "finish":
        if ctx.role != "orchestrator":
            return "ERROR: 只有主理人可以发布"
        ctx.summary = args.get("summary") or ""
        ctx.target_game = (args.get("game") or "").strip()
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
