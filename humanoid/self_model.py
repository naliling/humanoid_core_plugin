"""角色级自我认知（SelfModel）：她对自己的看法。

为什么单独一层：
- 人格文件（persona）是别人写给她的设定，只读，不许被覆盖；
- psyche 是「她对每个用户的印象与心事」，按 user_id 分文件；
- 这一层是「她本人」：跨用户、跨场景都成立的部分 —— 自我看法 / 偏好 / 信念 /
  能力 / 变化 / 矛盾。

落盘位置：roles[role]["self"]["self_model"]（角色级，不按 user 拆）。
经历流水账不在这里（见 experience.py 的独立 jsonl）。

六条硬边界（对应报告第六部分验收）：
1. 换用户不变：只读写角色级 self 桶，不含任何 user_key。
2. 不串人：条目内只允许出现「证据引用 id」，不许复制别的用户的私事原文。
3. 不回写 persona：本模块从不修改人设文本，只产出背景句。
4. 稳定认知必须带 evidence（经历/决策/用户原文 id）+ first_seen/last_seen +
   revision + confidence，缺证据的提案直接丢弃。
5. 一条聊天最多产出 candidate；稳定化要 ≥N 条独立证据且跨 ≥D 天。
6. 不新增每轮模型调用：反思是低频后台（interval + daily cap），注入是纯字符串
   拼接；条目可被 /拟人 自我 修正 / 撤销。

注入规则（用户 2026-12-04 明确要求，不许做成关键词闸门）：
- 只有 stable 进 prompt，candidate 只在面板可见；
- 按相关性挑（当前话题 / 当前目标 / 当前矛盾 / 关系阶段），但不做「命中才给」；
- 每条消息最多 1 行自我认知 + 1 行目标；
- 措词是「背景认知，不是台词」，句子以第三人称陈述，不许写成第一人称台词。
"""

from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

LOG_PREFIX_SELF = "[self_model]"

SELF_KEY = "self_model"

# 注入抬头。出站「照抄闸」按抬头放行背景块，缺抬头会被当成念稿删掉。
SELF_MARK = "〔她自己的底子〕"
GOAL_MARK = "〔她最近想干的事〕"

# 条目种类（报告第三部分原样）
KIND_SELF_VIEW = "self_view"
KIND_PREFERENCE = "preference"
KIND_BELIEF = "belief"
KIND_ABILITY = "ability"
KIND_CHANGE = "change"
KIND_CONTRADICTION = "contradiction"
KINDS: Tuple[str, ...] = (
    KIND_SELF_VIEW, KIND_PREFERENCE, KIND_BELIEF,
    KIND_ABILITY, KIND_CHANGE, KIND_CONTRADICTION,
)

STATUS_CANDIDATE = "candidate"
STATUS_STABLE = "stable"
STATUS_DISPUTED = "disputed"
STATUS_RETIRED = "retired"
STATUSES: Tuple[str, ...] = (
    STATUS_CANDIDATE, STATUS_STABLE, STATUS_DISPUTED, STATUS_RETIRED,
)

DEFAULT_MAX_ENTRIES = 240
DEFAULT_MAX_HISTORY = 160
DEFAULT_MAX_STATEMENT = 120
# 稳定化门槛：默认 ≥3 条独立证据、跨 ≥3 天
DEFAULT_PROMOTE_EVIDENCE = 3
DEFAULT_PROMOTE_DAYS = 3.0
# 自我认知行轮换：同一条至少隔 30 分钟才可能被再次挑中
DEFAULT_SHOW_COOLDOWN = 1800.0


def _now_or(now: Optional[float]) -> float:
    try:
        return float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        return time.time()


def _clamp01(value: Any) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(v) or math.isinf(v):
        return 0.0
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _clamp(value: Any, low: float, high: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return low
    if math.isnan(v) or math.isinf(v):
        return low
    return low if v < low else (high if v > high else v)


def _text(value: Any, limit: int = DEFAULT_MAX_STATEMENT) -> str:
    s = " ".join(str(value or "").split())
    if len(s) > limit:
        s = s[: max(1, limit - 1)] + "…"
    return s


def _stable_id(*parts: str) -> str:
    raw = "\u0001".join(str(p or "") for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _bigrams(text: str) -> set:
    s = "".join(ch for ch in str(text or "") if not ch.isspace())
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _similar(a: str, b: str) -> float:
    """两句话的字面重合度（2-gram Jaccard）。只用来去重与排序，不用于准入。"""
    ba, bb = _bigrams(a), _bigrams(b)
    if not ba or not bb:
        return 0.0
    inter = len(ba & bb)
    union = len(ba | bb)
    return inter / union if union else 0.0


# ─────────────────────────── 条目 ───────────────────────────


@dataclass
class SelfEntry:
    """一条关于她自己的认知。

    id 用 statement 的哈希前 16 位：同义句会合并进同一条并追加证据，
    避免每条聊天都长出一条「她有点内向」的重复条目。
    """

    id: str = ""
    kind: str = KIND_SELF_VIEW
    statement: str = ""
    source: str = "reflection"      # reflection | user_told | manual | migration
    evidence: List[str] = field(default_factory=list)
    confidence: float = 0.3
    status: str = STATUS_CANDIDATE
    first_seen: float = 0.0
    last_seen: float = 0.0
    revision: int = 1
    scope: str = "global"           # global | body
    sensitive: bool = False
    role_id: str = ""               # 桶收拢时用来判归属，缺省/不匹配的条目会被忽略
    last_shown_at: float = 0.0      # 注入轮换用，不是「最后修改」

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "statement": self.statement,
            "source": self.source,
            "evidence": list(self.evidence),
            "confidence": round(float(self.confidence), 3),
            "status": self.status,
            "first_seen": float(self.first_seen),
            "last_seen": float(self.last_seen),
            "revision": int(self.revision),
            "scope": self.scope,
            "sensitive": bool(self.sensitive),
            "role_id": self.role_id,
            "last_shown_at": float(self.last_shown_at),
        }

    @classmethod
    def from_dict(cls, data: Any) -> Optional["SelfEntry"]:
        if not isinstance(data, dict):
            return None
        statement = _text(data.get("statement"))
        if not statement:
            return None
        kind = str(data.get("kind") or KIND_SELF_VIEW)
        if kind not in KINDS:
            kind = KIND_SELF_VIEW
        status = str(data.get("status") or STATUS_CANDIDATE)
        if status not in STATUSES:
            status = STATUS_CANDIDATE
        evidence: List[str] = []
        raw_ev = data.get("evidence")
        if isinstance(raw_ev, (list, tuple)):
            for item in raw_ev:
                ref = _text(item, 80)
                if ref and ref not in evidence:
                    evidence.append(ref)
        return cls(
            id=str(data.get("id") or _stable_id(kind, statement))[:16],
            kind=kind,
            statement=statement,
            source=str(data.get("source") or "reflection")[:24],
            evidence=evidence,
            confidence=_clamp(data.get("confidence", 0.3), 0.0, 0.95),
            status=status,
            first_seen=float(data.get("first_seen") or 0.0),
            last_seen=float(data.get("last_seen") or 0.0),
            revision=max(1, int(float(data.get("revision") or 1))),
            scope=str(data.get("scope") or "global")[:24],
            sensitive=bool(data.get("sensitive", False)),
            role_id=str(data.get("role_id") or "")[:64],
            last_shown_at=float(data.get("last_shown_at") or 0.0),
        )

    def add_evidence(self, refs: Iterable[str], now: float) -> bool:
        added = False
        for ref in refs:
            ref = _text(ref, 80)
            if ref and ref not in self.evidence:
                self.evidence.append(ref)
                added = True
        if added:
            self.revision += 1
        self.last_seen = float(now)
        self.confidence = _clamp(self.confidence + (0.05 if added else 0.0), 0.0, 0.95)
        return added


# ─────────────────────────── 模型 ───────────────────────────


@dataclass
class SelfModel:
    role_id: str = ""
    entries: Dict[str, SelfEntry] = field(default_factory=dict)
    history: List[Dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0
    last_reflect_at: float = 0.0
    reflect_count_today: int = 0
    reflect_day: str = ""

    # ── 序列化 ──
    def to_dict(self) -> Dict[str, Any]:
        return {
            "role_id": self.role_id,
            "entries": {k: v.to_dict() for k, v in self.entries.items()},
            "history": [dict(h) for h in self.history if isinstance(h, dict)],
            "updated_at": float(self.updated_at),
            "last_reflect_at": float(self.last_reflect_at),
            "reflect_count_today": int(self.reflect_count_today),
            "reflect_day": self.reflect_day,
        }

    @classmethod
    def from_dict(cls, data: Any, role_id: str = "") -> "SelfModel":
        if not isinstance(data, dict):
            return cls(role_id=role_id)
        entries: Dict[str, SelfEntry] = {}
        raw = data.get("entries")
        if isinstance(raw, dict):
            for key, val in raw.items():
                entry = SelfEntry.from_dict(val)
                if entry is None:
                    continue
                key_s = str(key or entry.id)[:16]
                # 桶收拢可能把别的角色的 self 合并过来：角色不匹配的条目直接忽略
                if entry.role_id and role_id and entry.role_id != role_id:
                    continue
                if not entry.role_id:
                    entry.role_id = role_id
                entries[key_s] = entry
        elif isinstance(raw, (list, tuple)):
            for val in raw:
                entry = SelfEntry.from_dict(val)
                if entry is None:
                    continue
                if entry.role_id and role_id and entry.role_id != role_id:
                    continue
                if not entry.role_id:
                    entry.role_id = role_id
                entries[entry.id] = entry
        history: List[Dict[str, Any]] = []
        raw_h = data.get("history")
        if isinstance(raw_h, (list, tuple)):
            for item in raw_h:
                if isinstance(item, dict):
                    history.append(dict(item))
        return cls(
            role_id=role_id,
            entries=entries,
            history=history[-DEFAULT_MAX_HISTORY:],
            updated_at=float(data.get("updated_at") or 0.0),
            last_reflect_at=float(data.get("last_reflect_at") or 0.0),
            reflect_count_today=int(float(data.get("reflect_count_today") or 0)),
            reflect_day=str(data.get("reflect_day") or "")[:16],
        )

    # ── 查询 ──
    def by_status(self, *statuses: str) -> List[SelfEntry]:
        want = set(statuses)
        return [e for e in self.entries.values() if e.status in want]

    def stable(self) -> List[SelfEntry]:
        return self.by_status(STATUS_STABLE)

    def candidates(self) -> List[SelfEntry]:
        return self.by_status(STATUS_CANDIDATE)

    def disputed(self) -> List[SelfEntry]:
        return self.by_status(STATUS_DISPUTED)

    def get(self, entry_id: str) -> Optional[SelfEntry]:
        return self.entries.get(str(entry_id or "")[:16])

    def find_similar(self, statement: str, kind: str = "") -> Optional[SelfEntry]:
        best: Optional[SelfEntry] = None
        best_score = 0.0
        for entry in self.entries.values():
            if entry.status == STATUS_RETIRED:
                continue
            if kind and entry.kind != kind:
                continue
            score = _similar(entry.statement, statement)
            if score > best_score:
                best, best_score = entry, score
        return best if best_score >= 0.55 else None

    # ── 写入 ──
    def add_history(self, action: str, entry_id: str = "", statement: str = "",
                    now: Optional[float] = None, note: str = "") -> None:
        now = _now_or(now)
        self.history.append({
            "at": now,
            "action": str(action)[:24],
            "id": str(entry_id or "")[:16],
            "statement": _text(statement, 80),
            "note": _text(note, 80),
        })
        if len(self.history) > DEFAULT_MAX_HISTORY:
            del self.history[:-DEFAULT_MAX_HISTORY]

    def add_candidate(self, kind: str, statement: str, *, source: str = "reflection",
                      evidence: Optional[Sequence[str]] = None, confidence: float = 0.3,
                      sensitive: bool = False, now: Optional[float] = None,
                      role_id: str = "") -> Tuple[Optional[SelfEntry], str]:
        """返回 (条目, 结果)；结果 ∈ added | merged | duplicate | rejected。"""
        now = _now_or(now)
        statement = _text(statement)
        if not statement:
            return None, "rejected"
        kind = kind if kind in KINDS else KIND_SELF_VIEW
        refs = [r for r in (evidence or []) if _text(r, 80)]
        if not refs:
            # 边界 4：没有证据的提案一律不收
            return None, "rejected"
        existing = self.find_similar(statement, kind)
        if existing is not None:
            if existing.status == STATUS_STABLE:
                existing.add_evidence(refs, now)
                self.updated_at = now
                return existing, "duplicate"
            if existing.add_evidence(refs, now):
                self.updated_at = now
                return existing, "merged"
            existing.last_seen = now
            return existing, "duplicate"
        entry = SelfEntry(
            id=_stable_id(kind, statement),
            kind=kind,
            statement=statement,
            source=str(source or "reflection")[:24],
            evidence=list(refs),
            confidence=_clamp(confidence, 0.05, 0.9),
            status=STATUS_CANDIDATE,
            first_seen=now,
            last_seen=now,
            revision=1,
            sensitive=bool(sensitive),
            role_id=role_id or self.role_id,
        )
        if entry.id in self.entries:
            entry.id = _stable_id(kind, statement, str(now))
        self.entries[entry.id] = entry
        self.add_history("candidate", entry.id, statement, now=now, note=source)
        self.updated_at = now
        self.prune()
        return entry, "added"

    def promote(self, entry_id: str, *, min_evidence: int = DEFAULT_PROMOTE_EVIDENCE,
                min_days: float = DEFAULT_PROMOTE_DAYS, now: Optional[float] = None,
                force: bool = False) -> bool:
        """候选 → 稳定。门槛：独立证据条数与首末跨度；force 只给人工入口用。"""
        entry = self.get(entry_id)
        if entry is None or entry.status in (STATUS_STABLE, STATUS_RETIRED):
            return False
        now = _now_or(now)
        if not force:
            if len(entry.evidence) < int(min_evidence):
                return False
            span = max(0.0, float(entry.last_seen) - float(entry.first_seen))
            if span < float(min_days) * 86400.0:
                return False
        entry.status = STATUS_STABLE
        entry.revision += 1
        entry.last_seen = now
        self.add_history("promote", entry.id, entry.statement, now=now,
                         note="force" if force else "evidence")
        self.updated_at = now
        return True

    def retire(self, entry_id: str, *, note: str = "", now: Optional[float] = None) -> bool:
        entry = self.get(entry_id)
        if entry is None or entry.status == STATUS_RETIRED:
            return False
        now = _now_or(now)
        entry.status = STATUS_RETIRED
        entry.revision += 1
        self.add_history("retire", entry.id, entry.statement, now=now, note=note)
        self.updated_at = now
        return True

    def correct(self, entry_id: str, statement: str, *, now: Optional[float] = None) -> bool:
        """人工改口径：原文留在 history，条目换句子并回到候选（要重新攒证据）。"""
        entry = self.get(entry_id)
        statement = _text(statement)
        if entry is None or not statement:
            return False
        now = _now_or(now)
        old = entry.statement
        entry.statement = statement
        entry.source = "manual"
        entry.status = STATUS_CANDIDATE
        entry.revision += 1
        entry.confidence = _clamp(entry.confidence, 0.05, 0.6)
        self.add_history("correct", entry.id, statement, now=now, note=f"原：{old}")
        self.updated_at = now
        return True

    def mark_disputed(self, entry_id: str, note: str = "",
                      now: Optional[float] = None) -> bool:
        entry = self.get(entry_id)
        if entry is None:
            return False
        now = _now_or(now)
        entry.status = STATUS_DISPUTED
        entry.revision += 1
        self.add_history("disputed", entry.id, entry.statement, now=now, note=note)
        self.updated_at = now
        return True

    def prune(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> int:
        """按「稳定优先、再看最近活跃」裁到上限，退役条目最先走。"""
        if len(self.entries) <= int(max_entries):
            return 0
        order = {STATUS_RETIRED: 0, STATUS_DISPUTED: 1, STATUS_CANDIDATE: 2, STATUS_STABLE: 3}
        ranked = sorted(
            self.entries.values(),
            key=lambda e: (order.get(e.status, 0), float(e.last_seen)),
        )
        drop = len(self.entries) - int(max_entries)
        removed = 0
        stable_count = len(self.stable())
        for entry in ranked:
            if removed >= drop:
                break
            if entry.status == STATUS_STABLE and stable_count <= 12:
                continue
            self.entries.pop(entry.id, None)
            if entry.status == STATUS_STABLE:
                stable_count -= 1
            removed += 1
        return removed

    def counts(self) -> Dict[str, int]:
        out = {"stable": 0, "candidate": 0, "disputed": 0, "retired": 0}
        for entry in self.entries.values():
            out[entry.status] = out.get(entry.status, 0) + 1
        out["total"] = len(self.entries)
        return out


# ─────────────────────────── 存储 ───────────────────────────


class SelfStore:
    """读写 roles[role]["self"]["self_model"]，不额外落文件。"""

    def __init__(self, scope: Any, role_id: str, *,
                 config_provider: Optional[Callable[[], Any]] = None,
                 logger: Any = None):
        self._scope = scope
        self.role_id = str(role_id or "")
        self._config_provider = config_provider
        self.log = logger
        self._cache: Optional[SelfModel] = None

    def _cfg(self, name: str, default: Any) -> Any:
        provider = self._config_provider
        if provider is None:
            return default
        try:
            cfg = provider() if callable(provider) else provider
        except Exception:
            return default
        if cfg is None:
            return default
        if isinstance(cfg, dict):
            return cfg.get(name, default)
        return getattr(cfg, name, default)

    def load(self) -> SelfModel:
        if self._cache is not None:
            return self._cache
        raw = None
        try:
            raw = self._scope.get_self(SELF_KEY, None)
        except Exception:
            raw = None
        model = SelfModel.from_dict(raw, role_id=self.role_id)
        if not model.role_id:
            model.role_id = self.role_id
        self._cache = model
        return model

    def model(self) -> SelfModel:
        return self.load()

    def save(self, model: Optional[SelfModel] = None) -> bool:
        target = model or self._cache
        if target is None:
            return False
        self._cache = target
        try:
            self._scope.set_self(SELF_KEY, target.to_dict())
            return True
        except Exception as exc:
            if self.log:
                self.log.warning(f"{LOG_PREFIX_SELF} 保存失败：{exc}")
            return False

    def stable(self) -> List[SelfEntry]:
        return self.load().stable()

    def candidates(self) -> List[SelfEntry]:
        return self.load().candidates()


# ─────────────────────────── 注入 ───────────────────────────


def _relevance(entry: SelfEntry, text: str) -> float:
    if not text:
        return 0.0
    return _similar(entry.statement, text)


def pick_self_line(model: SelfModel, *, text: str = "", now: Optional[float] = None,
                   cooldown: float = DEFAULT_SHOW_COOLDOWN) -> Optional[SelfEntry]:
    """挑一条稳定的自我认知注入：相关性 + 轮换，不做「命中才给」的闸门。"""
    now = _now_or(now)
    pool = [e for e in model.stable() if e.scope != "private_life"]
    if not pool:
        pool = model.stable()
    if not pool:
        return None
    fresh = [e for e in pool if now - float(e.last_shown_at or 0.0) >= float(cooldown)]
    if fresh:
        pool = fresh
    best: Optional[SelfEntry] = None
    best_score = -1.0
    for entry in pool:
        rel = _relevance(entry, text)
        # 越久没露面越优先：长期不重复同一句，又不需要关键词命中
        idle = _clamp01((now - float(entry.last_shown_at or 0.0)) / 7200.0)
        score = rel * 0.55 + idle * 0.35 + float(entry.confidence) * 0.10
        if score > best_score:
            best, best_score = entry, score
    return best


def render_block(model: SelfModel, *, goals: Any = None, text: str = "",
                 max_self: int = 1, max_goal: int = 1,
                 now: Optional[float] = None) -> str:
    """拼注入块：最多 1 行自我认知 + 1 行目标，措词是背景而不是台词。"""
    now = _now_or(now)
    parts: List[str] = []
    entry = pick_self_line(model, text=text, now=now) if int(max_self) > 0 else None
    if entry is not None:
        statement = entry.statement.strip()
        parts.append(statement if statement.startswith("她") else f"她{statement}")
        entry.last_shown_at = now
    goal_line = ""
    if goals is not None and int(max_goal) > 0:
        try:
            goal_line = str(goals.render_inject_line(text=text, now=now) or "")
        except Exception:
            goal_line = ""
    if goal_line:
        parts.append(goal_line)
    if not parts:
        return ""
    body = "；".join(p.strip("；。 ") for p in parts if p.strip("；。 "))
    if not body:
        return ""
    return f"\n\n{SELF_MARK}\n（背景，不是台词）{body}。"


# ─────────────────────────── 反思 ───────────────────────────

REFLECT_PROMPT = """你在帮她整理「她对自己的认识」。只输出 JSON，不要解释。

她的人设（只读，不许改写、不许复述成台词）：
{persona}

最近发生过的、确实发生过的事（来自经历记录，只有这些算证据）：
{experiences}

她现在的自我认知条目（候选与稳定都在里面，stable 才是她认可的）：
{entries}

本次对话里她自己说的话：
{her_lines}

请判断：从上面这些**确实发生过的事**里，能不能看出关于「她本人」的新东西。

规则：
1. 只根据 experiences 与 her_lines 里的内容，不许编造；编不出就返回空数组。
2. evidence 必须逐条引用上面出现过的 id（形如 exp:xxxx），没有 id 的不要写。
3. 一条聊天最多给 2 条；宁可少给，不许把一次情绪当成她的性格。
4. decisions 只记**会影响走向**的选择（改计划、开始或放下目标、主动联系、独处/出门/休息），
   必须写清她选了什么；reason 只有她说得出为什么时才写，写不出就留空串，不许替她编理由。

输出格式：
{{"self": [{{"kind": "self_view|preference|belief|ability|change|contradiction",
            "statement": "以「她」开头的短句，不超过 40 字",
            "evidence": ["exp:xxxx"], "confidence": 0.2}}],
  "contradictions": [{{"statement": "和她现有条目冲突的地方", "evidence": ["exp:xxxx"]}}],
  "decisions": [{{"kind": "plan_change|goal_start|goal_drop|reach_out|retreat",
                 "context": "当时的情形，一句话", "options": ["考虑过的做法"],
                 "chosen": "她最后选的做法", "reason": "她自己的理由，写不出就空串",
                 "expected": "她当时以为会怎样"}}]}}
"""

# 决策只认这几类：会改变走向的选择。每句措辞、每次应答都不算。
DECISION_KINDS = ("plan_change", "goal_start", "goal_drop", "reach_out", "retreat")


class SelfWriter:
    """低频反思：把「确实发生过的事」算成候选认知 / 边界 / 授权。

    与 PsycheWriter 共用 gateway 与额度（purpose 复用日程预算），但写入完全分开：
    psyche 写用户级心事，这里写角色级自我认知。
    """

    def __init__(self, store: SelfStore, *, gateway: Any = None,
                 config: Any = None,
                 persona_provider: Optional[Callable[[], str]] = None,
                 experience_provider: Optional[Callable[..., Any]] = None,
                 goals_provider: Optional[Callable[..., Any]] = None,
                 decision_sink: Optional[Callable[..., Any]] = None,
                 logger: Any = None,
                 time_source: Optional[Callable[[], float]] = None):
        self.store = store
        self.gateway = gateway
        self._config = config
        self._persona_provider = persona_provider
        self._experience_provider = experience_provider
        self._goals_provider = goals_provider
        self._decision_sink = decision_sink
        self.log = logger
        self._time = time_source or time.time
        self.last_error = ""
        self.last_result = ""

    # ── 配置 ──
    def _cfg(self, name: str, default: Any) -> Any:
        cfg = self._config
        if cfg is None:
            return default
        try:
            cfg = cfg() if callable(cfg) else cfg
        except Exception:
            return default
        if cfg is None:
            return default
        if isinstance(cfg, dict):
            return cfg.get(name, default)
        return getattr(cfg, name, default)

    def _persona(self) -> str:
        provider = self._persona_provider
        if provider is None:
            return ""
        try:
            return str(provider() or "")
        except Exception:
            return ""

    def should_run(self, now: Optional[float] = None) -> bool:
        now = _now_or(now)
        model = self.store.model()
        interval = float(self._cfg("self_reflect_interval_seconds", 1800.0) or 1800.0)
        cap = int(self._cfg("self_reflect_daily_cap", 6) or 6)
        if model.last_reflect_at > 0 and now - model.last_reflect_at < interval:
            return False
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        if model.reflect_day != day:
            model.reflect_day = day
            model.reflect_count_today = 0
        return model.reflect_count_today < max(1, cap)

    # ── 主流程 ──
    async def reflect(self, *, user_id: str = "", her_lines: str = "",
                      now: Optional[float] = None) -> bool:
        self.last_error = ""
        self.last_result = ""
        if self.gateway is None:
            self.last_error = "没有可用的 gateway"
            return False
        now = _now_or(now)
        model = self.store.model()
        experiences = self._recent_experiences(limit=8)
        if not experiences:
            # 没有任何「确实发生过」的记录就不该反思：否则只能编
            self.last_result = "没有可用经历，跳过"
            return False
        prompt = REFLECT_PROMPT.format(
            persona=self._persona()[:600] or "（未设置）",
            experiences=self._render_experiences(experiences),
            entries=self._render_entries(model),
            her_lines=str(her_lines or "")[:400] or "（无）",
        )
        try:
            result = await self.gateway.generate(
                prompt=prompt,
                chain=self._cfg("schedule_provider_ids", ()),
                allow_global=bool(self._cfg("schedule_allow_global_fallback", True)),
                timeout=float(self._cfg(
                    "self_llm_timeout_seconds",
                    self._cfg("psyche_llm_timeout_seconds",
                              self._cfg("schedule_llm_timeout_seconds", 30)))),
                attempts_per_provider=1,
                purpose="日程生成",
                role_label=str(self.store.role_id or ""),
            )
        except Exception as exc:
            self.last_error = f"反思异常：{exc}"
            if self.log:
                self.log.warning(f"{LOG_PREFIX_SELF} {self.last_error}")
            return False
        if not getattr(result, "ok", False) or not getattr(result, "text", ""):
            self.last_error = "生成失败"
            return False
        data = _parse_json(getattr(result, "text", ""))
        if data is None:
            self.last_error = "生成结果不是合法 JSON"
            return False
        wrote = self.apply(
            data, now=now, user_id=user_id,
            known_experience_ids={e.get("id") for e in experiences if e.get("id")},
        )
        model.last_reflect_at = now
        model.reflect_day = time.strftime("%Y-%m-%d", time.localtime(now))
        model.reflect_count_today = int(model.reflect_count_today) + 1
        model.updated_at = now
        self.store.save(model)
        self.last_result = "写入" if wrote else "无可写内容"
        return wrote

    def apply(self, data: Dict[str, Any], *, now: Optional[float] = None,
              user_id: str = "", known_experience_ids: Optional[set] = None) -> bool:
        """把模型产出的 JSON 落成条目；证据不成立的提案直接丢。"""
        now = _now_or(now)
        model = self.store.model()
        known = set(known_experience_ids or set())
        wrote = False
        raw_items = data.get("self")
        if isinstance(raw_items, (list, tuple)):
            for item in list(raw_items)[:2]:
                if not isinstance(item, dict):
                    continue
                refs = self._valid_refs(item.get("evidence"), known)
                if not refs:
                    continue
                entry, outcome = model.add_candidate(
                    str(item.get("kind") or KIND_SELF_VIEW),
                    item.get("statement"),
                    source="reflection",
                    evidence=refs,
                    confidence=_clamp(item.get("confidence", 0.3), 0.05, 0.9),
                    sensitive=bool(item.get("sensitive", False)),
                    now=now,
                    role_id=self.store.role_id,
                )
                if entry is not None and outcome in ("added", "merged"):
                    wrote = True
        # 矛盾：记成 disputed 条目，进面板等人工裁决，不进 prompt
        raw_c = data.get("contradictions")
        if isinstance(raw_c, (list, tuple)):
            for item in list(raw_c)[:2]:
                if not isinstance(item, dict):
                    continue
                refs = self._valid_refs(item.get("evidence"), known)
                if not refs:
                    continue
                entry, outcome = model.add_candidate(
                    KIND_CONTRADICTION, item.get("statement"),
                    source="reflection", evidence=refs,
                    confidence=0.3, now=now, role_id=self.store.role_id,
                )
                if entry is not None and outcome in ("added", "merged"):
                    model.mark_disputed(entry.id, note="reflection", now=now)
                    wrote = True
        # 决策（P3）：她为什么这样选。这条只给「会改变走向」的选择，
        # 而且必须写清选了什么——只剩标签的记录，将来照样答不出理由。
        raw_d = data.get("decisions")
        if isinstance(raw_d, (list, tuple)) and self._decision_sink is not None:
            for item in list(raw_d)[:2]:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "")
                chosen = _text(item.get("chosen"), 200)
                if kind not in DECISION_KINDS or not chosen:
                    continue
                try:
                    self._decision_sink(
                        kind=kind,
                        context=_text(item.get("context"), 300),
                        chosen=chosen,
                        options=item.get("options"),
                        reason=_text(item.get("reason"), 400),
                        expected=_text(item.get("expected"), 300),
                        now=now,
                    )
                    wrote = True
                except Exception as exc:
                    if self.log is not None:
                        try:
                            self.log.debug(f"[humanoid] 决策记录失败: {exc}")
                        except Exception:
                            pass
        # 候选转正：证据条数与跨度都够了才升成「稳定」（稳定才进上下文）。
        # 这一段只判「够不够」，不产生新结论，所以不发模型调用。
        min_e = int(_clamp(self._cfg("self_promote_min_evidence", 3), 1.0, 10.0))
        min_d = float(_clamp(self._cfg("self_promote_min_days", 3.0), 0.0, 90.0))
        for entry in list(model.candidates()):
            if model.promote(
                entry.id,
                min_evidence=max(1, min_e),
                min_days=max(0.0, min_d),
                now=now,
            ):
                wrote = True
        if wrote:
            model.updated_at = now
            self.store.save(model)
        return wrote

    # ── 内部 ──
    def _valid_refs(self, raw: Any, known: set) -> List[str]:
        refs: List[str] = []
        if not isinstance(raw, (list, tuple)):
            return refs
        for item in raw:
            ref = _text(item, 80)
            if not ref:
                continue
            if ref.startswith("exp:") and known:
                if ref.split(":", 1)[1] not in known:
                    continue
            refs.append(ref)
            if len(refs) >= 4:
                break
        return refs

    def _recent_experiences(self, limit: int = 8) -> List[Dict[str, Any]]:
        provider = self._experience_provider
        if provider is None:
            return []
        try:
            items = provider(limit=limit, kinds=("actual", "failure", "change"))
        except TypeError:
            try:
                items = provider(limit)
            except Exception:
                return []
        except Exception:
            return []
        out: List[Dict[str, Any]] = []
        for item in items or []:
            if not isinstance(item, dict):
                try:
                    item = item.to_dict()
                except Exception:
                    continue
            if str(item.get("kind") or "") in ("generated", "hypothesis", "planned"):
                continue
            out.append(item)
        return out[: int(limit)]

    @staticmethod
    def _render_experiences(items: Sequence[Dict[str, Any]]) -> str:
        lines = []
        for item in items:
            lines.append(
                f"- id=exp:{item.get('id')}｜{item.get('kind')}｜"
                f"{_text(item.get('what'), 60)}｜{_text(item.get('when_text'), 20)}"
            )
        return "\n".join(lines) or "（无）"

    @staticmethod
    def _render_entries(model: SelfModel) -> str:
        lines = []
        for entry in list(model.entries.values())[-20:]:
            lines.append(f"- [{entry.status}] {entry.statement}（证据 {len(entry.evidence)} 条）")
        return "\n".join(lines) or "（尚无）"


def _parse_json(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出里取第一个 JSON 对象（容忍围栏与前后废话）。"""
    import json

    raw = str(text or "").strip()
    if not raw:
        return None
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


__all__ = [
    "SELF_KEY", "SELF_MARK", "GOAL_MARK",
    "KIND_SELF_VIEW", "KIND_PREFERENCE", "KIND_BELIEF", "KIND_ABILITY",
    "KIND_CHANGE", "KIND_CONTRADICTION", "KINDS",
    "STATUS_CANDIDATE", "STATUS_STABLE", "STATUS_DISPUTED", "STATUS_RETIRED",
    "SelfEntry", "SelfModel", "SelfStore", "SelfWriter",
    "pick_self_line", "render_block", "REFLECT_PROMPT",
]
