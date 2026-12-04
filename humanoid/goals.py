"""长期目标（PersonalGoals）：她自己想做的事，带起因、进度、障碍与下一步。

存储：roles[role]["self"]["goals"]（角色级，跨用户）。目标可以暂停 / 放弃 / 完成，
每次变更都留下历史（谁改的、改前改后、为什么），不做「只增不减」的流水账。

边界（报告验收 6）：
- 目标必须能暂停、放弃、改变，且改有记录；
- 目标不是「用户要我做的事」：cause 写她自己为什么想做；
- 每条消息最多注入 1 行目标，且不写成台词。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

LOG_PREFIX_GOAL = "[goals]"

GOALS_KEY = "goals"

STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_DONE = "done"
STATUS_ABANDONED = "abandoned"
STATUSES = (STATUS_ACTIVE, STATUS_PAUSED, STATUS_DONE, STATUS_ABANDONED)

DEFAULT_MAX_ACTIVE = 5
DEFAULT_MAX_GOALS = 60
MAX_HISTORY_PER_GOAL = 20


def _now_or(now: Optional[float]) -> float:
    try:
        return float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        return time.time()


def _text(value: Any, limit: int = 120) -> str:
    s = " ".join(str(value or "").split())
    if len(s) > limit:
        s = s[: max(1, limit - 1)] + "…"
    return s


def _clip(value: Any, low: float, high: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return low
    return low if v < low else (high if v > high else v)


def _gid(title: str, now: float) -> str:
    return hashlib.sha256(f"{title}|{int(now)}".encode("utf-8")).hexdigest()[:12]


@dataclass
class Goal:
    id: str = ""
    title: str = ""
    cause: str = ""                 # 她为什么要做这件事
    status: str = STATUS_ACTIVE
    progress: float = 0.0           # 0..1
    obstacles: List[str] = field(default_factory=list)
    last_action: str = ""
    next_step: str = ""
    evidence: List[str] = field(default_factory=list)   # exp:/decision:/msg: 引用
    priority: int = 3               # 1 最高 .. 5 最低
    created_at: float = 0.0
    updated_at: float = 0.0
    role_id: str = ""
    history: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "cause": self.cause,
            "status": self.status,
            "progress": round(float(self.progress), 3),
            "obstacles": list(self.obstacles)[:8],
            "last_action": self.last_action,
            "next_step": self.next_step,
            "evidence": list(self.evidence)[:12],
            "priority": int(self.priority),
            "created_at": float(self.created_at),
            "updated_at": float(self.updated_at),
            "role_id": self.role_id,
            "history": [dict(h) for h in self.history if isinstance(h, dict)][-MAX_HISTORY_PER_GOAL:],
        }

    @classmethod
    def from_dict(cls, data: Any) -> Optional["Goal"]:
        if not isinstance(data, dict):
            return None
        title = _text(data.get("title"), 80)
        if not title:
            return None
        status = str(data.get("status") or STATUS_ACTIVE)
        if status not in STATUSES:
            status = STATUS_ACTIVE
        obstacles: List[str] = []
        raw_o = data.get("obstacles")
        if isinstance(raw_o, (list, tuple)):
            for item in raw_o:
                s = _text(item, 60)
                if s and s not in obstacles:
                    obstacles.append(s)
        evidence: List[str] = []
        raw_e = data.get("evidence")
        if isinstance(raw_e, (list, tuple)):
            for item in raw_e:
                s = _text(item, 80)
                if s and s not in evidence:
                    evidence.append(s)
        history: List[Dict[str, Any]] = []
        raw_h = data.get("history")
        if isinstance(raw_h, (list, tuple)):
            for item in raw_h:
                if isinstance(item, dict):
                    history.append(dict(item))
        return cls(
            id=str(data.get("id") or _gid(title, 0.0))[:12],
            title=title,
            cause=_text(data.get("cause"), 120),
            status=status,
            progress=_clip(data.get("progress", 0.0), 0.0, 1.0),
            obstacles=obstacles,
            last_action=_text(data.get("last_action"), 80),
            next_step=_text(data.get("next_step"), 80),
            evidence=evidence,
            priority=int(_clip(data.get("priority", 3), 1, 5)),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            role_id=str(data.get("role_id") or "")[:64],
            history=history[-MAX_HISTORY_PER_GOAL:],
        )

    def log(self, action: str, now: float, note: str = "", before: str = "") -> None:
        self.history.append({
            "at": now, "action": str(action)[:20],
            "note": _text(note, 80), "before": _text(before, 80),
        })
        if len(self.history) > MAX_HISTORY_PER_GOAL:
            del self.history[:-MAX_HISTORY_PER_GOAL]
        self.updated_at = now

    def is_open(self) -> bool:
        return self.status in (STATUS_ACTIVE, STATUS_PAUSED)


@dataclass
class GoalBook:
    role_id: str = ""
    goals: Dict[str, Goal] = field(default_factory=dict)
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role_id": self.role_id,
            "goals": {k: v.to_dict() for k, v in self.goals.items()},
            "updated_at": float(self.updated_at),
        }

    @classmethod
    def from_dict(cls, data: Any, role_id: str = "") -> "GoalBook":
        if not isinstance(data, dict):
            return cls(role_id=role_id)
        goals: Dict[str, Goal] = {}
        raw = data.get("goals")
        if isinstance(raw, dict):
            for key, val in raw.items():
                goal = Goal.from_dict(val)
                if goal is None:
                    continue
                if goal.role_id and role_id and goal.role_id != role_id:
                    continue
                if not goal.role_id:
                    goal.role_id = role_id
                goals[str(key or goal.id)[:12]] = goal
        elif isinstance(raw, (list, tuple)):
            for val in raw:
                goal = Goal.from_dict(val)
                if goal is None:
                    continue
                if goal.role_id and role_id and goal.role_id != role_id:
                    continue
                if not goal.role_id:
                    goal.role_id = role_id
                goals[goal.id] = goal
        return cls(role_id=role_id, goals=goals,
                   updated_at=float(data.get("updated_at") or 0.0))

    # ── 查询 ──
    def active(self) -> List[Goal]:
        items = [g for g in self.goals.values() if g.status == STATUS_ACTIVE]
        return sorted(items, key=lambda g: (int(g.priority), -float(g.updated_at)))

    def paused(self) -> List[Goal]:
        return [g for g in self.goals.values() if g.status == STATUS_PAUSED]

    def open_goals(self) -> List[Goal]:
        return self.active() + self.paused()

    def get(self, goal_id: str) -> Optional[Goal]:
        return self.goals.get(str(goal_id or "")[:12])

    # ── 写入 ──
    def add(self, title: str, *, cause: str = "", priority: int = 3,
            next_step: str = "", evidence: Optional[Sequence[str]] = None,
            now: Optional[float] = None, role_id: str = "",
            max_active: int = DEFAULT_MAX_ACTIVE) -> Optional[Goal]:
        now = _now_or(now)
        title = _text(title, 80)
        if not title:
            return None
        for goal in self.goals.values():
            if goal.status in (STATUS_ACTIVE, STATUS_PAUSED) and goal.title == title:
                # 同名目标不重复建，只更新下一步
                if next_step:
                    goal.next_step = _text(next_step, 80)
                goal.log("touch", now, note="同名目标已存在")
                self.updated_at = now
                return goal
        # 超上限时把最旧、优先级最低的活跃目标降为暂停，而不是丢弃（留历史）。
        # 循环到腾出位置为止：只压一条的话，上限设 2 而手上有 4 条时还是 3 条活跃，
        # 上限根本不起作用。优先级比新目标高的那些不动——她很在乎的事不该被挤掉。
        limit = max(1, int(max_active))
        while len(self.active()) >= limit:
            stale = sorted(self.active(), key=lambda g: (int(g.priority) * -1, float(g.updated_at)))
            if not stale:
                break
            victim = stale[-1]
            if int(victim.priority) < int(priority):
                break
            before = victim.status
            victim.status = STATUS_PAUSED
            victim.log("pause", now, note="目标过多，自动挂起", before=before)
        goal = Goal(
            id=_gid(title, now),
            title=title,
            cause=_text(cause, 120),
            status=STATUS_ACTIVE,
            progress=0.0,
            next_step=_text(next_step, 80),
            evidence=[e for e in (evidence or []) if _text(e, 80)][:12],
            priority=int(_clip(priority, 1, 5)),
            created_at=now,
            updated_at=now,
            role_id=role_id or self.role_id,
        )
        goal.log("create", now, note=_text(cause, 60))
        self.goals[goal.id] = goal
        self.updated_at = now
        self.prune()
        return goal

    def update(self, goal_id: str, *, progress: Optional[float] = None,
               next_step: Optional[str] = None, last_action: Optional[str] = None,
               obstacles: Optional[Sequence[str]] = None,
               priority: Optional[int] = None, evidence: Optional[Sequence[str]] = None,
               now: Optional[float] = None) -> bool:
        goal = self.get(goal_id)
        if goal is None:
            return False
        now = _now_or(now)
        changed = False
        if progress is not None:
            new_progress = _clip(progress, 0.0, 1.0)
            if abs(new_progress - float(goal.progress)) >= 0.01:
                goal.progress = new_progress
                changed = True
        if next_step is not None:
            text = _text(next_step, 80)
            if text != goal.next_step:
                goal.next_step = text
                changed = True
        if last_action is not None:
            text = _text(last_action, 80)
            if text != goal.last_action:
                goal.last_action = text
                changed = True
        if obstacles is not None:
            items = [_text(o, 60) for o in obstacles if _text(o, 60)]
            if items != goal.obstacles:
                goal.obstacles = items[:8]
                changed = True
        if priority is not None:
            p = int(_clip(priority, 1, 5))
            if p != int(goal.priority):
                goal.priority = p
                changed = True
        if evidence:
            for ref in evidence:
                ref = _text(ref, 80)
                if ref and ref not in goal.evidence:
                    goal.evidence.append(ref)
                    changed = True
            goal.evidence = goal.evidence[:12]
        if changed:
            goal.log("update", now)
            self.updated_at = now
        return changed

    def set_status(self, goal_id: str, status: str, *, note: str = "",
                   now: Optional[float] = None) -> bool:
        goal = self.get(goal_id)
        if goal is None or status not in STATUSES:
            return False
        if goal.status == status:
            return False
        now = _now_or(now)
        before = goal.status
        goal.status = status
        if status == STATUS_DONE:
            goal.progress = 1.0
        goal.log(status, now, note=note, before=before)
        self.updated_at = now
        return True

    def pause(self, goal_id: str, *, note: str = "", now: Optional[float] = None) -> bool:
        return self.set_status(goal_id, STATUS_PAUSED, note=note, now=now)

    def resume(self, goal_id: str, *, note: str = "", now: Optional[float] = None) -> bool:
        return self.set_status(goal_id, STATUS_ACTIVE, note=note, now=now)

    def done(self, goal_id: str, *, note: str = "", now: Optional[float] = None) -> bool:
        return self.set_status(goal_id, STATUS_DONE, note=note, now=now)

    def abandon(self, goal_id: str, *, note: str = "", now: Optional[float] = None) -> bool:
        return self.set_status(goal_id, STATUS_ABANDONED, note=note, now=now)

    def prune(self, max_goals: int = DEFAULT_MAX_GOALS) -> int:
        if len(self.goals) <= int(max_goals):
            return 0
        order = {STATUS_ABANDONED: 0, STATUS_DONE: 1, STATUS_PAUSED: 2, STATUS_ACTIVE: 3}
        ranked = sorted(self.goals.values(),
                        key=lambda g: (order.get(g.status, 0), float(g.updated_at)))
        removed = 0
        for goal in ranked:
            if len(self.goals) - removed <= int(max_goals):
                break
            if goal.status == STATUS_ACTIVE:
                continue
            self.goals.pop(goal.id, None)
            removed += 1
        return removed

    # ── 注入 ──
    def render_inject_line(self, *, text: str = "", now: Optional[float] = None) -> str:
        """一行目标背景：她在做什么、卡在哪、下一步。不写台词。"""
        now = _now_or(now)
        active = self.active()
        if not active:
            return ""
        best = active[0]
        if text:
            best_score = -1.0
            for goal in active:
                score = 0.0
                blob = f"{goal.title}{goal.next_step}{goal.last_action}"
                if any(ch and ch in text for ch in set(blob) - set(" 的了是在") and ch.strip()):
                    score += 0.4
                score += (6 - int(goal.priority)) * 0.1
                if score > best_score:
                    best, best_score = goal, score
        bits = [f"她最近在{best.title}"]
        if best.progress > 0.05:
            bits.append(f"已经推进到 {int(best.progress * 100)}%")
        if best.obstacles:
            bits.append(f"卡在{best.obstacles[0]}")
        if best.next_step:
            bits.append(f"下一步想{best.next_step}")
        elif best.last_action:
            bits.append(f"上次做到{best.last_action}")
        return "，".join(bits)

    def render_panel(self, *, now: Optional[float] = None) -> List[str]:
        now = _now_or(now)
        lines: List[str] = []
        active = self.active()
        paused = self.paused()
        lines.append(f"进行中 {len(active)} 个｜挂起 {len(paused)} 个｜共 {len(self.goals)} 个")
        for goal in active + paused:
            mark = "▶" if goal.status == STATUS_ACTIVE else "‖"
            progress = f"{int(goal.progress * 100)}%"
            line = f"{mark} [{goal.id}] {goal.title}（{progress}，优先级 {goal.priority}）"
            lines.append(line)
            if goal.cause:
                lines.append(f"    起因：{goal.cause}")
            if goal.obstacles:
                lines.append(f"    障碍：{'、'.join(goal.obstacles[:3])}")
            if goal.next_step:
                lines.append(f"    下一步：{goal.next_step}")
            if goal.last_action:
                lines.append(f"    上次：{goal.last_action}")
            if goal.evidence:
                lines.append(f"    证据：{'、'.join(goal.evidence[:3])}")
        done = [g for g in self.goals.values() if g.status in (STATUS_DONE, STATUS_ABANDONED)]
        if done:
            tail = "、".join(f"{g.title}（{g.status}）" for g in sorted(
                done, key=lambda g: -float(g.updated_at))[:6])
            lines.append(f"已结束：{tail}")
        return lines


class GoalsStore:
    """读写 roles[role]["self"]["goals"]。"""

    def __init__(self, scope: Any, role_id: str, *,
                 config_provider: Optional[Callable[[], Any]] = None,
                 logger: Any = None):
        self._scope = scope
        self.role_id = str(role_id or "")
        self._config_provider = config_provider
        self.log = logger
        self._cache: Optional[GoalBook] = None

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

    def load(self) -> GoalBook:
        if self._cache is not None:
            return self._cache
        raw = None
        try:
            raw = self._scope.get_self(GOALS_KEY, None)
        except Exception:
            raw = None
        book = GoalBook.from_dict(raw, role_id=self.role_id)
        if not book.role_id:
            book.role_id = self.role_id
        self._cache = book
        return book

    def book(self) -> GoalBook:
        return self.load()

    def save(self, book: Optional[GoalBook] = None) -> bool:
        target = book or self._cache
        if target is None:
            return False
        self._cache = target
        try:
            self._scope.set_self(GOALS_KEY, target.to_dict())
            return True
        except Exception as exc:
            if self.log:
                self.log.warning(f"{LOG_PREFIX_GOAL} 保存失败：{exc}")
            return False

    def max_active(self) -> int:
        try:
            return int(self._cfg("goals_max_active", DEFAULT_MAX_ACTIVE) or DEFAULT_MAX_ACTIVE)
        except (TypeError, ValueError):
            return DEFAULT_MAX_ACTIVE

    def add(self, title: str, **kwargs: Any) -> Optional[Goal]:
        book = self.load()
        kwargs.setdefault("role_id", self.role_id)
        goal = book.add(title, max_active=self.max_active(), **kwargs)
        if goal is not None:
            self.save(book)
        return goal

    def active(self) -> List[Goal]:
        return self.load().active()

    def render_inject_line(self, **kwargs: Any) -> str:
        try:
            return self.load().render_inject_line(**kwargs)
        except Exception:
            return ""


__all__ = [
    "GOALS_KEY", "STATUS_ACTIVE", "STATUS_PAUSED", "STATUS_DONE", "STATUS_ABANDONED",
    "Goal", "GoalBook", "GoalsStore",
]
