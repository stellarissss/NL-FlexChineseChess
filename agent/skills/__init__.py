"""技能库：确定性加载 / 匹配 + 自进化原语（契约 V4.3.0 §4.1/4.2/4.3）。

设计约束：
  · 主理人 system prompt 常驻 INDEX.md（≤60 行），子 agent 按需注入正文（≤3 份、每份 ≤120 行）；
  · load_index / load_skill / match_skills 全部为**纯确定性**函数：无 LLM、无阻塞、无网络；
  · 防路径穿越：skill_id 只允许 [a-z0-9-]+，非法 id 一律返回空串/空列表；
  · 任何文件缺失 / 格式坏一律静默降级为空，绝不影响 agent 主流程；
  · 自进化只产出 evolved/ 候选 + EVOLVE_LOG.jsonl，**不自动覆盖主库**；
  · 防膨胀铁律（MAX_SKILLS / 行数 / 字节 / 近似去重 / job 成败 / 候选隔离）在本模块以
    纯函数实现，可独立单测（tools/selftest.py --unit）。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

SKILLS_DIR = Path(__file__).resolve().parent
INDEX_PATH = SKILLS_DIR / "INDEX.md"
EVOLVED_DIR = SKILLS_DIR / "evolved"
EVOLVE_LOG = SKILLS_DIR / "EVOLVE_LOG.jsonl"

# 契约 §4.2：只接受 [a-z0-9-]+；这一条同时挡住 ../、绝对路径、Windows 盘符与后缀注入。
_SAFE_ID = re.compile(r"^[a-z0-9-]+$")

# 契约 §4.3 防膨胀铁律的可调常量（纯函数直接引用，便于单测）。
MAX_SKILLS = 80
MAX_SKILL_LINES = 120
MAX_SKILL_BYTES = 4 * 1024
DEDUP_THRESHOLD = 0.7
MAX_INJECT_SKILLS = 3
MIN_MATCH_SCORE = 2           # 低于此分视为「不相关」，不注入正文（按需而非凑数）

_FRONT = re.compile(r"\A\s*---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)
_INDEX_ENTRY = re.compile(r"^\s*-\s*\[([a-z0-9-]+)\]\s*(.*)$")
_WORD = re.compile(r"[a-z0-9_]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")


# ── 通用小工具（纯函数）───────────────────────────────────────────────────
def safe_skill_id(skill_id: Any) -> str:
    """合法 skill_id 原样返回（strip 后），否则返回 ''。防路径穿越的第一道闸。"""
    s = str(skill_id or "").strip()
    return s if _SAFE_ID.fullmatch(s) else ""


def tokenize(text: Any) -> Set[str]:
    """中英混合分词：英文/数字按词，中文按单字 + 相邻二元组。

    纯字符串运算、无外部依赖；用于 match_skills 的关键词命中与近似去重。
    """
    s = str(text or "").lower()
    out: Set[str] = set(_WORD.findall(s))
    for run in _CJK.findall(s):
        # 单字（如「改」「棋」）几乎出现在每个技能里，会制造大量假阳性；
        # 只用相邻二元组 + 完整短词，既能命中「五子棋 / 换棋种」也不误伤无关任务。
        for i in range(len(run) - 1):
            out.add(run[i:i + 2])
        if 0 < len(run) <= 3:
            out.add(run)
    return out


def _read_text(path: Path, max_bytes: int = 0) -> str:
    try:
        raw = path.read_bytes()
    except Exception:
        return ""
    if max_bytes and len(raw) > max_bytes:
        raw = raw[:max_bytes]
    try:
        return raw.decode("utf-8", errors="replace")
    except Exception:
        return ""


def _limit_lines(text: str, max_lines: int = MAX_SKILL_LINES) -> str:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text.rstrip() + "\n"
    return "\n".join(lines[:max_lines]).rstrip() + "\n"


def _parse_frontmatter(text: str) -> Dict[str, Any]:
    """解析 skill md 的 YAML-lite frontmatter（id/name/tags/when），坏格式返回 {}。"""
    m = _FRONT.match(text or "")
    if not m:
        return {}
    meta: Dict[str, Any] = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip().lower(), v.strip()
        if k in ("id", "name", "when"):
            meta[k] = v.strip('"').strip("'")
        elif k == "tags":
            body = v.strip().lstrip("[").rstrip("]")
            meta["tags"] = [t.strip().strip('"').strip("'")
                            for t in body.split(",") if t.strip()]
    return meta


def _first_paragraph(body: str) -> str:
    """取「## 何时用」后第一段（用于近似去重），没有就取 frontmatter 后的前几行。"""
    try:
        idx = body.find("## 何时用")
        seg = body[idx + len("## 何时用"):] if idx >= 0 else body
    except Exception:
        seg = body
    lines = [ln.strip() for ln in seg.splitlines()]
    picked: List[str] = []
    for ln in lines:
        if not ln:
            if picked:
                break
            continue
        if ln.startswith("#"):
            break
        picked.append(ln.lstrip("-*· "))
        if len(picked) >= 3:
            break
    return " ".join(picked)


# ── 契约 §4.2：注入接口（纯确定性，失败静默）───────────────────────────────
def load_index() -> str:
    """读 INDEX.md 全文，供 system_prompt 常驻注入；缺失/过大降级为空。"""
    text = _read_text(INDEX_PATH, max_bytes=16 * 1024)
    if not text.strip():
        return ""
    lines = [ln for ln in text.splitlines() if ln.strip()][:60]  # 契约：≤60 行
    return "\n".join(lines).rstrip() + "\n"


def skills_index_lines() -> int:
    """当前 INDEX.md 有效行数（snapshot 可观测字段）。"""
    return len([ln for ln in load_index().splitlines() if ln.strip()])


def _library_paths() -> List[Path]:
    """主库技能文件（不含 INDEX / evolved 候选 / 隐藏文件）；排序保证确定性。"""
    out: List[Path] = []
    try:
        for sub in sorted(SKILLS_DIR.iterdir(), key=lambda p: p.name):
            if not sub.is_dir() or sub.name.startswith(".") or sub.name == "evolved":
                continue
            for p in sorted(sub.glob("*.md"), key=lambda p: p.name):
                if p.name != "INDEX.md":
                    out.append(p)
    except Exception:
        pass
    return out


def _skill_from_path(path: Path) -> Optional[Dict[str, Any]]:
    text = _read_text(path, max_bytes=MAX_SKILL_BYTES + 2048)
    if not text.strip():
        return None
    meta = _parse_frontmatter(text)
    sid = safe_skill_id(meta.get("id") or path.stem)
    if not sid:
        return None
    tags = meta.get("tags") or []
    if not isinstance(tags, list):
        tags = [str(tags)]
    return {
        "id": sid,
        "name": str(meta.get("name") or sid),
        "tags": [str(t) for t in tags][:12],
        "when": str(meta.get("when") or ""),
        "body": _limit_lines(text),
        "first": _first_paragraph(text),
        "path": str(path),
    }


def all_skills() -> List[Dict[str, Any]]:
    """主库全部技能（每个字段都已截断到契约上限）；文件坏/缺失自动跳过。"""
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for p in _library_paths():
        s = _skill_from_path(p)
        if not s or s["id"] in seen:
            continue
        seen.add(s["id"])
        out.append(s)
    return out


def skill_count() -> int:
    """主库技能数（snapshot 可观测字段 / MAX_SKILLS 硬上限判定）。"""
    return len(all_skills())


def load_skill(skill_id: str) -> str:
    """读单个技能正文；非法 id / 文件缺失 / 格式坏一律返回 ''（静默降级）。

    只从**主库**加载：evolved/ 候选不自动进主库（契约 §4.3 铁律 6）。
    """
    sid = safe_skill_id(skill_id)
    if not sid:
        return ""
    for p in _library_paths():
        if p.stem == sid:
            text = _read_text(p, max_bytes=MAX_SKILL_BYTES + 2048)
            if not text.strip() or not _parse_frontmatter(text):
                return ""
            return _limit_lines(text)
    return ""


def match_skills(command: str, tags_hint: Optional[Sequence[str]] = None,
                 limit: int = MAX_INJECT_SKILLS) -> List[str]:
    """确定性匹配：tag/关键词命中计数排序，返回最相关的 ≤limit 个 skill_id。

    无 LLM、无阻塞、无 I/O 之外的副作用。显式 tags_hint 命中权重更高；得分相同按 id
    字典序，保证同样输入永远得到同样输出（可复现、可单测）。返回 id 天然去重。
    """
    try:
        cap = max(0, min(int(limit), MAX_INJECT_SKILLS))
    except Exception:
        cap = MAX_INJECT_SKILLS
    if cap == 0:
        return []
    hint_tokens = set(tokenize(" ".join(str(t) for t in (tags_hint or []))))
    q = tokenize(command) | tokenize(" ".join(tags_hint or []))
    if not q and not hint_tokens:
        return []
    scored: List[Tuple[int, str]] = []
    for sk in all_skills():
        hay = tokenize(" ".join([sk["id"], str(sk.get("name") or ""),
                                 " ".join(sk.get("tags") or []),
                                 str(sk.get("when") or ""), _first_paragraph(sk.get("body") or "")]))
        hits = len(q & hay)
        bonus = len(hint_tokens & (set(sk.get("tags") or []) | tokenize(sk["id"])))
        score = hits + 2 * bonus
        # 至少 2 个 token 命中（或 1 个显式 tag 命中）才算「相关」，避免给每个工人
        # 都塞满技能正文——按需注入的前提是真的命中，而不是凑数。
        if score >= MIN_MATCH_SCORE:
            scored.append((score, str(sk["id"])))
    scored.sort(key=lambda x: (-x[0], x[1]))   # 分高优先；同分按 id 字典序 → 确定性
    return [sid for _, sid in scored[:max(0, cap)]]


def inject_skill_bodies(command: str, skill_ids: Optional[Sequence[str]] = None,
                        limit: int = MAX_INJECT_SKILLS) -> str:
    """给 worker/spawn_workers 用的「相关技能正文」块（≤limit 份，每份 ≤120 行）。

    显式 skill_ids 优先；不足再以 match_skills 补齐。任一技能读失败静默跳过。
    """
    ids: List[str] = []
    for sid in (skill_ids or []):
        sid = safe_skill_id(sid)
        if sid and sid not in ids:
            ids.append(sid)
    if len(ids) < limit:
        for sid in match_skills(command, limit=limit):
            if sid not in ids:
                ids.append(sid)
    ids = ids[:max(0, int(limit))]
    blocks: List[str] = []
    for sid in ids:
        body = load_skill(sid)
        if body:
            blocks.append(f"### 技能 {sid}\n{body.rstrip()}")
    if not blocks:
        return ""
    return ("【相关技能（按需取用，非硬性规则）】\n" + "\n\n".join(blocks)).strip() + "\n"


# ── 契约 §4.3：自进化原语（纯函数，可单测）─────────────────────────────────
def dedup_score(new: Dict[str, Any], old: Dict[str, Any]) -> float:
    """新技能与现有技能在 id/name/tags/首段 上的 token 重合度（0~1，纯函数）。

    单一大 Jaccard 会被 tags 数量稀释（同 id 同名的技能也可能只有 0.1），
    因此：**同 id 直接判 1.0**；否则先看 name/tags/首段三个字段里最高两项是否
    都 ≥0.7（两项同时高度重合才算重复，避免共用一个通用 tag 就误判），
    是则取这两项均值；否则退回全字段 Jaccard。全程确定性、无 LLM。
    """
    def jac(a: Set[str], b: Set[str]) -> float:
        if not a or not b:
            return 0.0
        return len(a & b) / float(len(a | b))

    def parts(d: Dict[str, Any]) -> Tuple[Set[str], Set[str], Set[str], Set[str]]:
        return (tokenize(d.get("id") or ""),
                tokenize(d.get("name") or ""),
                tokenize(" ".join(str(t) for t in (d.get("tags") or []))),
                tokenize(d.get("first") or ""))

    nid, nname, ntags, nfirst = parts(new)
    oid, oname, otags, ofirst = parts(old)
    if nid and nid == oid:
        return 1.0
    fields = sorted((jac(nname, oname), jac(ntags, otags), jac(nfirst, ofirst)),
                    reverse=True)
    all_new = nid | nname | ntags | nfirst
    all_old = oid | oname | otags | ofirst
    combo = jac(all_new, all_old)
    if fields[0] >= DEDUP_THRESHOLD and fields[1] >= DEDUP_THRESHOLD:
        return max(combo, (fields[0] + fields[1]) / 2.0)
    return combo


def _proposal_tokens(p: Dict[str, Any]) -> Set[str]:
    return tokenize(" ".join([
        str(p.get("id") or ""), str(p.get("name") or ""),
        " ".join(str(t) for t in (p.get("tags") or [])),
        str(p.get("when") or ""), _first_paragraph(str(p.get("body") or ""))]))


def plan_evolution(proposal: Dict[str, Any], existing: Sequence[Dict[str, Any]],
                   job_ok: bool, compile_ok: bool) -> Dict[str, Any]:
    """把一条 LLM 提案收敛为四操作之一；纯函数、全铁律、无 I/O。

    返回 {"op","skill_id","reason","body","candidate_only"}。op ∈ ADD/UPVOTE/
    DOWNVOTE/EDIT/NONE。任何判定失败给 NONE（后台静默丢弃）。

    铁律映射：
      1) 总数 ≥80 → 不再 ADD，改 UPVOTE/EDIT 现有；
      2) 正文 >120 行或 >4KB → DOWNVOTE（拒绝并记录原因）；
      3) 与现有重合度 ≥0.7 → 改 UPVOTE/EDIT，不 ADD；
      4) job!=done 或有编译硬错 → 只允许「反例」候选（candidate_only=True）；
      5) LLM 超时/失败由调度器负责静默（本函数只收结果）；
      6) 候选一律不覆盖主库（candidate_only 由写侧强制，主库只认 UPVOTE/EDIT）。
    """
    p = dict(proposal or {})
    sid = safe_skill_id(p.get("id"))
    if not sid:
        return {"op": "NONE", "skill_id": "", "reason": "非法 id（防路径穿越）",
                "body": "", "candidate_only": True}
    body = str(p.get("body") or "").rstrip() + "\n"
    reason = str(p.get("reason") or "")[:200]

    def result(op: str, target: str, why: str, cand: bool = True,
               text: str = "") -> Dict[str, Any]:
        return {"op": op, "skill_id": target, "reason": why[:200],
                "body": text, "candidate_only": cand}

    # 铁律 2：体积超限 → DOWNVOTE（不入库）
    if len(body.splitlines()) > MAX_SKILL_LINES or len(body.encode("utf-8")) > MAX_SKILL_BYTES:
        return result("DOWNVOTE", sid,
                      f"正文超限（{len(body.splitlines())} 行 / {len(body.encode('utf-8'))}B）拒绝入库；" + reason,
                      True, body)

    existing = [s for s in (existing or []) if isinstance(s, dict)]
    by_id = {str(s.get("id") or ""): s for s in existing}
    near = ""
    near_score = 0.0
    for s in existing:
        # 铁律 3：id/name/tags/首段 token 重合度 ≥0.7 判重复
        score = dedup_score(
            {"id": sid, "name": p.get("name") or "", "tags": p.get("tags") or [],
             "when": p.get("when") or "", "first": _first_paragraph(body)},
            {"id": s.get("id") or "", "name": s.get("name") or "",
             "tags": s.get("tags") or [], "when": s.get("when") or "",
             "first": s.get("first") or ""})
        if score > near_score:
            near, near_score = str(s.get("id") or ""), score

    duplicate = near_score >= DEDUP_THRESHOLD and bool(near)
    full = len(existing) >= MAX_SKILLS
    has_text = bool(body.strip())

    # 铁律 3/1：重复或主库满 → 禁止 ADD，收敛为 UPVOTE / EDIT
    if duplicate or full:
        if has_text and (duplicate or not by_id.get(sid)):
            op = "EDIT"
            target = near if duplicate else sid
            why = (f"近似去重 score={near_score:.2f}" if duplicate else
                   f"主库已满 {len(existing)}/{MAX_SKILLS}")
            return result(op, target, why + "；修订现有候选而非新增", True, body)
        return result("UPVOTE", near or sid,
                      ("近似去重" if duplicate else "主库已满") + "；仅提升命中权重", True)

    # 铁律 4：只有成功且无编译硬错才提炼正向技巧；失败 job 只能产出反例候选
    if not (job_ok and compile_ok):
        return result("ADD", sid,
                      ("失败 job / 编译有硬错：仅反例候选，待人工审阅" + ("；" + reason if reason else "")),
                      True, body)

    return result("ADD", sid, reason or "成功轨迹的新技巧（候选，待审阅）", True, body)


def append_evolve_log(rec: Dict[str, Any]) -> bool:
    """append 一行 {ts,from_job,op,skill_id,reason}；失败静默。"""
    try:
        row = {
            "ts": float(rec.get("ts") or time.time()),
            "from_job": str(rec.get("from_job") or ""),
            "op": str(rec.get("op") or "NONE"),
            "skill_id": str(rec.get("skill_id") or ""),
            "reason": str(rec.get("reason") or "")[:200],
        }
        EVOLVED_DIR.mkdir(parents=True, exist_ok=True)
        with EVOLVE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def last_evolve_op() -> str:
    """从 EVOLVE_LOG.jsonl 尾部取最后一次 op（snapshot 可观测字段）；读坏返回 ''。"""
    try:
        lines = [ln for ln in EVOLVE_LOG.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return ""
        row = json.loads(lines[-1])
        return str(row.get("op") or "")
    except Exception:
        return ""


def write_candidate(plan: Dict[str, Any]) -> str:
    """把候选写到 evolved/<id>[-ts].md（绝不写主库）；返回候选路径，失败返回 ''。"""
    sid = safe_skill_id(plan.get("skill_id"))
    body = str(plan.get("body") or "")
    if not sid or not body.strip():
        return ""
    try:
        EVOLVED_DIR.mkdir(parents=True, exist_ok=True)
        base = EVOLVED_DIR / f"{sid}.md"
        if base.exists():
            base = EVOLVED_DIR / f"{sid}-{int(time.time() * 1000)}.md"
        head = (f"---\nid: {sid}\nname: {sid}\ntags: [evolved]\n"
                f'when: "候选技能（{plan.get("op") or "ADD"}），待人工审阅"\n---\n\n')
        base.write_text(head + body.lstrip("\n"), encoding="utf-8")
        return str(base)
    except Exception:
        return ""
