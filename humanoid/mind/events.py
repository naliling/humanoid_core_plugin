"""事件生命周期与话题账本（Mind Runtime）。

核心规则：
* 事实/事件有状态：new → active（已注入）→ expressed（已说出口）→ cooling → retired/expired。
* 同一个 topic 一旦 expressed，在冷却期内不再进入注入。
* 助手说过的话记进话题账本；相似内容（bigram Jaccard）不会因为「历史里还留着」
  而变成下一轮的默认台词——投影层会明确告诉模型「这件事先放下」。
"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

NEW = "new"
ACTIVE = "active"
EXPRESSED = "expressed"
COOLING = "cooling"
RETIRED = "retired"
EXPIRED = "expired"

LIVE_STATES = (NEW, ACTIVE)
DEFAULT_TTL = 1800.0
MAX_EVENTS = 40
MAX_TOPICS = 40
TOPIC_WINDOW_SECONDS = 6 * 3600.0
REPEAT_COOLDOWN_SECONDS = 4 * 3600.0
# 一轮提示词构建只预留事件，不直接表达；租约到期后其他 turn 可以重新占用。
RESERVATION_LEASE_SECONDS = 120.0
RELEVANCE_THRESHOLD = 0.22

_NOISE = re.compile(r"[\s，。！？、,.!?;:；：\"'“”‘’（）()\[\]【】…—~～]+")


def _num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out and out not in (float("inf"), float("-inf")) else default


def _norm(text: str) -> str:
    return _NOISE.sub("", str(text or "")).lower()


def _bigrams(text: str) -> set:
    clean = _norm(text)
    if len(clean) <= 1:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def similarity(a: str, b: str) -> float:
    ga, gb = _bigrams(a), _bigrams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / max(1, len(ga | gb))


class EventStore:
    """按用户存在 RoleScope 的 ``mind_events`` / ``mind_topics`` 里。"""

    EVENTS_KEY = "mind_events"
    TOPICS_KEY = "mind_topics"

    def __init__(self, scope: Any, now_fn: Any = None) -> None:
        self._scope = scope
        self._now = now_fn or time.time

    def _read(self, user_id: str, key: str) -> List[Dict[str, Any]]:
        try:
            raw = self._scope.peek_user(str(user_id), key, None)
        except Exception:
            raw = None
        if not isinstance(raw, list):
            return []
        return [row for row in raw if isinstance(row, dict)]

    def _write(self, user_id: str, key: str, rows: List[Dict[str, Any]]) -> None:
        try:
            self._scope.set_user(str(user_id), key, rows)
        except Exception:
            pass

    # ── 事件 ──────────────────────────────────────────────
    def expire(self, user_id: str, now: Optional[float] = None) -> List[Dict[str, Any]]:
        moment = _num(now, _num(self._now()))
        rows = self._read(user_id, self.EVENTS_KEY)
        kept: List[Dict[str, Any]] = []
        for row in rows:
            state = str(row.get("state") or NEW)
            expires = _num(row.get("expires_at"), 0.0)
            if state in (RETIRED, EXPIRED):
                continue
            if state == EXPRESSED:
                # 已表达的事件在冷却期内保留：recently_expressed 靠它挡住同一话题的重复注入。
                expressed_at = _num(row.get("expressed_at"), 0.0)
                if not expressed_at or moment - expressed_at > REPEAT_COOLDOWN_SECONDS:
                    continue
                kept.append(row)
                continue
            if state == COOLING and expires and moment > expires:
                continue
            if expires and moment > expires:
                continue
            kept.append(row)
        if len(kept) != len(rows):
            self._write(user_id, self.EVENTS_KEY, kept)
        return kept

    def add(
        self,
        user_id: str,
        kind: str,
        *,
        topic: str = "",
        text: str = "",
        now: Optional[float] = None,
        ttl: float = DEFAULT_TTL,
        importance: float = 0.5,
        payload: Optional[Dict[str, Any]] = None,
        dedupe: bool = True,
    ) -> Optional[Dict[str, Any]]:
        moment = _num(now, _num(self._now()))
        rows = self.expire(user_id, moment)
        topic_key = str(topic or kind or "event")
        if dedupe:
            for row in rows:
                if str(row.get("topic") or "") == topic_key and str(row.get("state") or NEW) in LIVE_STATES:
                    row["ts"] = moment
                    row["expires_at"] = moment + max(60.0, float(ttl))
                    if payload:
                        row["payload"] = dict(payload)
                    self._write(user_id, self.EVENTS_KEY, rows)
                    return row
        # 同一 topic 刚表达过：冷却期内不再生成新的注入事件。
        if self.recently_expressed(user_id, topic_key, moment):
            return None
        event = {
            "id": hashlib.sha1(f"{topic_key}:{moment}:{kind}".encode("utf-8")).hexdigest()[:12],
            "kind": str(kind or "event"),
            "topic": topic_key,
            "text": str(text or "")[:200],
            "state": NEW,
            "ts": moment,
            "expires_at": moment + max(60.0, float(ttl)),
            "presented_at": 0.0,
            "expressed_at": 0.0,
            "importance": max(0.0, min(1.0, _num(importance, 0.5))),
            "payload": dict(payload or {}),
            "reserved_by": "",
            "reserved_at": 0.0,
            "reserved_until": 0.0,
        }
        rows.append(event)
        rows = rows[-MAX_EVENTS:]
        self._write(user_id, self.EVENTS_KEY, rows)
        return event

    def live(self, user_id: str, now: Optional[float] = None, *, only_new: bool = True) -> List[Dict[str, Any]]:
        rows = self.expire(user_id, now)
        if only_new:
            return [row for row in rows if str(row.get("state") or NEW) == NEW]
        return [row for row in rows if str(row.get("state") or NEW) in LIVE_STATES]

    def mark_presented(self, user_id: str, event_ids: Iterable[str], now: Optional[float] = None) -> None:
        moment = _num(now, _num(self._now()))
        wanted = {str(i) for i in event_ids if str(i)}
        if not wanted:
            return
        rows = self._read(user_id, self.EVENTS_KEY)
        changed = False
        for row in rows:
            if str(row.get("id") or "") in wanted and str(row.get("state") or NEW) == NEW:
                row["state"] = ACTIVE
                row["presented_at"] = moment
                changed = True
        if changed:
            self._write(user_id, self.EVENTS_KEY, rows)

    def express(self, user_id: str, text: str, now: Optional[float] = None) -> List[str]:
        """兼容旧调用：把已注入事件标成 expressed。新链路使用 commit_turn。"""
        moment = _num(now, _num(self._now()))
        rows = self._read(user_id, self.EVENTS_KEY)
        expressed: List[str] = []
        for row in rows:
            if str(row.get("state") or NEW) == ACTIVE:
                row["state"] = EXPRESSED
                row["expressed_at"] = moment
                expressed.append(str(row.get("topic") or ""))
        if expressed:
            self._write(user_id, self.EVENTS_KEY, rows)
        self.record_topic(user_id, text, moment)
        return expressed

    # ── 按 turn 预留/提交/释放 ─────────────────────────────
    def reserve(
        self,
        user_id: str,
        turn_id: str,
        now: Optional[float] = None,
        *,
        limit: int = 2,
        require_text: bool = False,
    ) -> List[Dict[str, Any]]:
        """为当前 turn 预留事件；同一事件不会被两个并发 turn 同时占用。"""
        moment = _num(now, _num(self._now()))
        turn = str(turn_id or "").strip()
        if not turn:
            return []
        rows = self.expire(user_id, moment)
        picked: List[Dict[str, Any]] = []
        picked_ids: set = set()

        def eligible(row: Dict[str, Any]) -> bool:
            if str(row.get("state") or NEW) not in LIVE_STATES:
                return False
            if require_text:
                if str(row.get("topic") or "") == "return_gap":
                    return False
                if not str(row.get("text") or "").strip():
                    return False
            return True

        for row in rows:
            if len(picked) >= max(1, int(limit or 1)):
                break
            if not eligible(row):
                continue
            rid = str(row.get("id") or "")
            if rid in picked_ids:
                continue
            if str(row.get("reserved_by") or "") == turn and _num(row.get("reserved_until"), 0.0) > moment:
                picked.append(row)
                picked_ids.add(rid)
        for row in rows:
            if len(picked) >= max(1, int(limit or 1)):
                break
            if not eligible(row):
                continue
            rid = str(row.get("id") or "")
            if rid in picked_ids:
                continue
            owner = str(row.get("reserved_by") or "")
            until = _num(row.get("reserved_until"), 0.0)
            if owner and owner != turn and until > moment:
                continue
            row["reserved_by"] = turn
            row["reserved_at"] = moment
            row["reserved_until"] = moment + RESERVATION_LEASE_SECONDS
            picked.append(row)
            picked_ids.add(rid)
        if picked_ids:
            self._write(user_id, self.EVENTS_KEY, rows)
        return picked

    def release(
        self,
        user_id: str,
        turn_id: str,
        event_ids: Optional[Iterable[str]] = None,
        now: Optional[float] = None,
    ) -> List[str]:
        """释放当前 turn 的预留，事件保持 NEW/ACTIVE，之后可再次注入。"""
        moment = _num(now, _num(self._now()))
        turn = str(turn_id or "").strip()
        if not turn:
            return []
        wanted = {str(i) for i in (event_ids or []) if str(i)}
        rows = self._read(user_id, self.EVENTS_KEY)
        released: List[str] = []
        for row in rows:
            if str(row.get("reserved_by") or "") != turn:
                continue
            rid = str(row.get("id") or "")
            if wanted and rid not in wanted:
                continue
            row["reserved_by"] = ""
            row["reserved_at"] = 0.0
            row["reserved_until"] = 0.0
            released.append(rid)
        if released:
            self._write(user_id, self.EVENTS_KEY, rows)
        return released

    def commit_turn(
        self,
        user_id: str,
        turn_id: str,
        text: str,
        now: Optional[float] = None,
        *,
        event_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, List[str]]:
        """真实出站成功后提交当前 turn 的事件。

        只有文本与事件可保守确认相关时才标 EXPRESSED；无关回复只释放预留，
        事件保留给后续轮次，避免把没说过的事误记为已表达。
        """
        moment = _num(now, _num(self._now()))
        turn = str(turn_id or "").strip()
        out: Dict[str, List[str]] = {"expressed": [], "released": []}
        if not turn:
            if str(text or "").strip():
                self.record_topic(user_id, text, moment)
            return out
        wanted = {str(i) for i in (event_ids or []) if str(i)}
        rows = self._read(user_id, self.EVENTS_KEY)
        changed = False
        for row in rows:
            if str(row.get("reserved_by") or "") != turn:
                continue
            rid = str(row.get("id") or "")
            if wanted and rid not in wanted:
                continue
            body = str(row.get("text") or "").strip()
            relevant = bool(body) and similarity(text, body) >= RELEVANCE_THRESHOLD
            if relevant:
                row["state"] = EXPRESSED
                row["expressed_at"] = moment
                out["expressed"].append(rid)
            else:
                out["released"].append(rid)
            row["reserved_by"] = ""
            row["reserved_at"] = 0.0
            row["reserved_until"] = 0.0
            changed = True
        if changed:
            self._write(user_id, self.EVENTS_KEY, rows)
        if str(text or "").strip():
            self.record_topic(user_id, text, moment)
        return out

    def recently_expressed(self, user_id: str, topic: str, now: float, window: float = REPEAT_COOLDOWN_SECONDS) -> bool:
        rows = self._read(user_id, self.EVENTS_KEY)
        for row in rows:
            if str(row.get("topic") or "") != str(topic):
                continue
            if str(row.get("state") or "") != EXPRESSED:
                continue
            at = _num(row.get("expressed_at"), 0.0)
            if at and 0 <= now - at < window:
                return True
        return False

    # ── 话题账本 ──────────────────────────────────────────
    def record_topic(self, user_id: str, text: str, now: Optional[float] = None) -> None:
        body = " ".join(str(text or "").split())[:160]
        if not body:
            return
        moment = _num(now, _num(self._now()))
        rows = self._read(user_id, self.TOPICS_KEY)
        rows.append({"text": body, "ts": moment})
        rows = rows[-MAX_TOPICS:]
        self._write(user_id, self.TOPICS_KEY, rows)

    def recent_topics(self, user_id: str, now: Optional[float] = None, limit: int = 6) -> List[Dict[str, Any]]:
        moment = _num(now, _num(self._now()))
        rows = self._read(user_id, self.TOPICS_KEY)
        fresh = [
            row for row in rows
            if _num(row.get("ts"), 0.0) and 0 <= moment - _num(row.get("ts"), 0.0) <= TOPIC_WINDOW_SECONDS
        ]
        return fresh[-max(1, limit):]

    def similar_to_recent(self, user_id: str, text: str, now: Optional[float] = None, threshold: float = 0.5) -> Optional[Dict[str, Any]]:
        for row in reversed(self.recent_topics(user_id, now, limit=10)):
            if similarity(text, str(row.get("text") or "")) >= threshold:
                return row
        return None

    def last_topic(self, user_id: str, now: Optional[float] = None) -> str:
        rows = self.recent_topics(user_id, now, limit=1)
        return str(rows[-1].get("text") or "") if rows else ""
