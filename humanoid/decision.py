"""个人主体层 · 决策记录（P3：自主判断与结果追踪）。

记什么：改计划、开始/放弃一个目标、主动联系、独处/出门/休息——
这些是真正改变走向的选择，也是「她为什么这样选」唯一能回答得出来的素材。
不记什么：每句寒暄、每次措辞。流水账记满之后照样答不出理由，只会更难查。

存储：roles[role]["self"]["decisions"]，角色级（换谁跟她聊，她的选择史还是她的）。
变更留痕迹：每条只在收尾时补 actual/outcome，不改写当初的 reason/expected。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

DECISIONS_KEY = "decisions"

KIND_PLAN = "plan_change"
KIND_GOAL_START = "goal_start"
KIND_GOAL_DROP = "goal_drop"
KIND_REACH_OUT = "reach_out"
KIND_RETREAT = "retreat"
KINDS = (KIND_PLAN, KIND_GOAL_START, KIND_GOAL_DROP, KIND_REACH_OUT, KIND_RETREAT)

KIND_LABELS = {
    KIND_PLAN: "改了计划",
    KIND_GOAL_START: "开始一个目标",
    KIND_GOAL_DROP: "放下一个目标",
    KIND_REACH_OUT: "主动联系",
    KIND_RETREAT: "独处/出门/休息",
}

DEFAULT_MAX_ITEMS = 120


def _now_or(now: Optional[float]) -> float:
    if now is None:
        return time.time()
    try:
        return float(now)
    except (TypeError, ValueError):
        return time.time()


def _text(value: Any, limit: int = 200) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _stamp(at: float) -> str:
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(at)))
    except (TypeError, ValueError, OSError):
        return ""


@dataclass
class Decision:
    """一次选择的理由与结果。expected 是当时的预期，actual 是后来的实情。"""

    id: str
    kind: str
    context: str = ""
    options: List[str] = field(default_factory=list)
    chosen: str = ""
    reason: str = ""
    expected: str = ""
    actual: str = ""
    outcome: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    reflection_at: float = 0.0
    linked_goal_id: str = ""
    linked_experience_id: str = ""
    role_id: str = ""

    @property
    def label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind or "选择")

    @property
    def settled(self) -> bool:
        return bool(str(self.outcome or "").strip())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "context": self.context,
            "options": list(self.options),
            "chosen": self.chosen,
            "reason": self.reason,
            "expected": self.expected,
            "actual": self.actual,
            "outcome": self.outcome,
            "created_at": float(self.created_at),
            "updated_at": float(self.updated_at),
            "reflection_at": float(self.reflection_at),
            "linked_goal_id": self.linked_goal_id,
            "linked_experience_id": self.linked_experience_id,
            "role_id": self.role_id,
        }

    @classmethod
    def from_dict(cls, data: Any, role_id: str = "") -> Optional["Decision"]:
        if not isinstance(data, dict):
            return None
        kind = str(data.get("kind", "") or "")
        if kind not in KINDS:
            return None
        rid = str(data.get("role_id", "") or "")
        if rid and role_id and rid != role_id:
            # 人格桶收拢时可能把别的角色的条目并进来；宁可丢这一条，也不串人。
            return None
        options: List[str] = []
        raw_options = data.get("options")
        if isinstance(raw_options, (list, tuple)):
            options = [_text(item, 80) for item in raw_options if str(item or "").strip()][:6]
        try:
            created = float(data.get("created_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            created = 0.0
        try:
            updated = float(data.get("updated_at", created) or created)
        except (TypeError, ValueError):
            updated = created
        try:
            reflected = float(data.get("reflection_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            reflected = 0.0
        return cls(
            id=str(data.get("id", "") or ""),
            kind=kind,
            context=_text(data.get("context"), 300),
            options=options,
            chosen=_text(data.get("chosen"), 200),
            reason=_text(data.get("reason"), 400),
            expected=_text(data.get("expected"), 300),
            actual=_text(data.get("actual"), 300),
            outcome=_text(data.get("outcome"), 200),
            created_at=created,
            updated_at=updated,
            reflection_at=reflected,
            linked_goal_id=str(data.get("linked_goal_id", "") or ""),
            linked_experience_id=str(data.get("linked_experience_id", "") or ""),
            role_id=rid or role_id,
        )


@dataclass
class DecisionLog:
    """角色级的选择史。只追加、只收尾，不回头改写当初的理由。"""

    role_id: str = ""
    items: List[Decision] = field(default_factory=list)
    updated_at: float = 0.0

    def add(
        self,
        kind: str,
        context: str,
        chosen: str,
        *,
        options: Optional[List[str]] = None,
        reason: str = "",
        expected: str = "",
        linked_goal_id: str = "",
        linked_experience_id: str = "",
        now: Optional[float] = None,
        role_id: str = "",
        max_items: int = DEFAULT_MAX_ITEMS,
    ) -> Optional[Decision]:
        """记一次选择。没写清「选了什么」的直接丢——只剩标签的记录回答不了任何问题。"""
        if kind not in KINDS:
            return None
        chosen_text = _text(chosen, 200)
        if not chosen_text:
            return None
        at = _now_or(now)
        seed = "|".join([str(role_id or self.role_id), str(at), kind, chosen_text])
        item = Decision(
            id=hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12],
            kind=kind,
            context=_text(context, 300),
            options=[_text(x, 80) for x in (options or []) if str(x or "").strip()][:6],
            chosen=chosen_text,
            reason=_text(reason, 400),
            expected=_text(expected, 300),
            created_at=at,
            updated_at=at,
            linked_goal_id=str(linked_goal_id or ""),
            linked_experience_id=str(linked_experience_id or ""),
            role_id=str(role_id or self.role_id),
        )
        self.items.append(item)
        self.updated_at = at
        self.prune(max_items)
        return item

    def get(self, decision_id: str) -> Optional[Decision]:
        key = str(decision_id or "").strip().lower()
        if not key:
            return None
        for item in self.items:
            if str(item.id).lower().startswith(key):
                return item
        return None

    def pending(self, limit: int = 5) -> List[Decision]:
        """还没收尾的选择（有预期、没实情）——下次反思最先该对账的就是这些。"""
        out = [item for item in self.items if not item.settled]
        return out[-limit:] if limit > 0 else out

    def settle(
        self,
        decision_id: str,
        *,
        actual: str = "",
        outcome: str = "",
        now: Optional[float] = None,
    ) -> bool:
        item = self.get(decision_id)
        if item is None:
            return False
        at = _now_or(now)
        if actual:
            item.actual = _text(actual, 300)
        if outcome:
            item.outcome = _text(outcome, 200)
        item.updated_at = at
        item.reflection_at = at
        self.updated_at = at
        return True

    def prune(self, max_items: int = DEFAULT_MAX_ITEMS) -> None:
        limit = max(10, int(max_items or DEFAULT_MAX_ITEMS))
        if len(self.items) <= limit:
            return
        # 留最近的：老的收尾条目先走，未收尾的尽量留（还要对账）。
        settled = [item for item in self.items if item.settled]
        out = self.items[-limit:]
        keep_ids = {item.id for item in out}
        for item in settled:
            if len(out) >= limit:
                break
            if item.id not in keep_ids:
                out.insert(0, item)
                keep_ids.add(item.id)
        out.sort(key=lambda x: float(x.created_at or 0.0))
        self.items = out[-limit:]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role_id": self.role_id,
            "updated_at": float(self.updated_at),
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: Any, role_id: str = "") -> "DecisionLog":
        log = cls(role_id=role_id)
        if not isinstance(data, dict):
            return log
        raw = data.get("items")
        if isinstance(raw, (list, tuple)):
            for row in raw:
                item = Decision.from_dict(row, role_id)
                if item is not None:
                    log.items.append(item)
        try:
            log.updated_at = float(data.get("updated_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            log.updated_at = 0.0
        return log


class DecisionStore:
    """决策记录的存取（角色级，落在 roles[role]["self"]["decisions"]）。"""

    def __init__(self, scope: Any, role_id: str, *, config_provider: Any = None,
                 logger: Any = None):
        self.scope = scope
        self.role_id = str(role_id or "")
        self._config = config_provider
        self.log = logger
        self._log: Optional[DecisionLog] = None

    def _max_items(self) -> int:
        cfg = self._config
        try:
            cfg = cfg() if callable(cfg) else cfg
        except Exception:
            return DEFAULT_MAX_ITEMS
        try:
            return max(10, int(getattr(cfg, "decisions_max_items", DEFAULT_MAX_ITEMS) or DEFAULT_MAX_ITEMS))
        except (TypeError, ValueError, AttributeError):
            return DEFAULT_MAX_ITEMS

    def load(self) -> DecisionLog:
        raw = None
        try:
            raw = self.scope.get_self(DECISIONS_KEY, None)
        except Exception:
            raw = None
        self._log = DecisionLog.from_dict(raw, self.role_id)
        self._log.role_id = self.role_id
        return self._log

    def log_book(self) -> DecisionLog:
        if self._log is None:
            return self.load()
        return self._log

    def save(self, log: Optional[DecisionLog] = None) -> bool:
        target = log or self._log
        if target is None:
            return False
        try:
            self.scope.set_self(DECISIONS_KEY, target.to_dict())
        except Exception as exc:
            if self.log is not None:
                try:
                    self.log.debug(f"[humanoid] 决策记录保存失败: {exc}")
                except Exception:
                    pass
            return False
        self._log = target
        return True

    def add(self, kind: str, context: str, chosen: str, **kwargs: Any) -> Optional[Decision]:
        book = self.log_book()
        item = book.add(
            kind, context, chosen,
            role_id=self.role_id, max_items=self._max_items(), **kwargs
        )
        if item is not None:
            self.save(book)
        return item

    def recent(self, limit: int = 8) -> List[Decision]:
        book = self.log_book()
        if limit <= 0:
            return list(book.items)
        return book.items[-limit:]

    def panel_lines(self, *, limit: int = 10) -> List[str]:
        book = self.log_book()
        if not book.items:
            return []
        lines: List[str] = ["〔她做过的选择 · 最近 " + str(min(limit, len(book.items))) + " 次〕"]
        for item in book.items[-limit:]:
            head = "- " + item.id[:6] + " " + _stamp(item.created_at) + " " + item.label
            if item.context:
                head += "｜" + item.context
            lines.append(head)
            if item.chosen:
                lines.append("  选的是：" + item.chosen)
            if item.reason:
                lines.append("  因为：" + item.reason)
            if item.expected:
                lines.append("  当时以为：" + item.expected)
            if item.actual:
                lines.append("  实际：" + item.actual)
            if item.outcome:
                lines.append("  结果：" + item.outcome)
        return lines


def render_inject_line(log: DecisionLog, *, limit: int = 1) -> str:
    """把最近一次「她自己的决定」压成一行背景。没决定过就是空串。"""
    if log is None or not log.items:
        return ""
    parts: List[str] = []
    for item in log.items[-max(1, limit):]:
        chunk = item.label
        if item.chosen:
            chunk += "：" + item.chosen
        if item.reason:
            chunk += "（因为" + item.reason + "）"
        parts.append(chunk)
    return "；".join(parts)

