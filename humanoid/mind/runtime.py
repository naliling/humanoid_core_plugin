"""Mind Runtime：事件、情绪、时间与话题账本的统一入口。

它接管三件以前散落在各处的事：
1. 间隔事件只在「刚发生」时影响情绪，不再把「4 小时」写成句子每轮注入；
2. 情绪由事件评价驱动，随时间衰减，不再每轮从 5×5 表里抽一句台词；
3. 助手说过的话题记进账本，已表达的事件退役，复读会被投影层明确按住。
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional

from .emotions import EmotionRuntime
from .events import ACTIVE, EXPRESSED, EventStore

# 「四个小时去哪了」这类追问：命中时说明模型正在复读时间间隔。
_GAP_QUESTION = re.compile(
    r"(\d+|几|四|三|两|一|半|那|这)?个?(小时|钟头|分钟)[^。！？]{0,12}"
    r"(去哪|哪去|干嘛|干什么|没吭声|没回|没说话|消失|不见|交代|去哪了)"
)
_GAP_TOPIC_WORDS = ("没吭声", "到底去哪", "去哪了", "消失", "没回我", "没理我", "交代")

_DIRECTION_BY_KIND = {
    "share": "分享一件自己的小事",
    "presence": "自然说一下此刻在做什么",
    "ask": "提出一个有上下文的问题",
    "question": "提出一个有上下文的问题",
    "probe": "轻轻确认对方近况",
    "continue": "自然接续共同话题",
    "greet": "轻松打个招呼",
    "care": "表达关心",
    "loop": "自然接续共同话题",
    "promise": "自然接续共同话题",
}


def _gap_text(gap: float) -> str:
    if gap >= 86400:
        return f"{int(gap // 86400)}天"
    if gap >= 3600:
        return f"{int(gap // 3600)}小时"
    return f"{max(1, int(gap // 60))}分钟"


class MindRuntime:
    def __init__(self, core: Any) -> None:
        self._core = core
        self._scope = core._scope
        self._now = core.now_epoch
        self.events = EventStore(self._scope, self._now)
        self.emotions = EmotionRuntime(self._scope, self._now)

    # ── 开关 ──────────────────────────────────────────────
    def enabled(self) -> bool:
        try:
            return bool(getattr(self._core.config, "mind_runtime_enabled", True))
        except Exception:
            return True

    # ── 事件输入 ──────────────────────────────────────────
    def observe_inbound(
        self,
        user_id: str,
        text: str,
        now: Optional[float] = None,
        *,
        gap_seconds: Optional[float] = None,
        is_group: bool = False,
    ) -> None:
        if not self.enabled() or not user_id:
            return
        moment = float(now) if now is not None else float(self._now())
        try:
            self.events.expire(user_id, moment)
            self.emotions.decay(user_id, moment)
        except Exception:
            pass
        gap = 0.0
        try:
            gap = float(gap_seconds or 0.0)
        except (TypeError, ValueError):
            gap = 0.0
        if gap >= 300.0 and not is_group:
            # 时间间隔只作为参数：进情绪、进事件账本，不生成要念出来的句子。
            self.events.add(
                user_id, "return_gap", topic="return_gap",
                now=moment, ttl=1800.0,
                importance=min(0.9, 0.35 + gap / 43200.0),
                payload={"gap_seconds": gap},
            )
            if gap >= 1800.0:
                self.emotions.feel(
                    user_id, "期待", 0.30, cause="TA隔了一阵才回来", target="peer", now=moment
                )
            if gap >= 3 * 3600.0:
                self.emotions.feel(
                    user_id, "不安", 0.22, cause="TA隔了很久才回来", target="peer", now=moment
                )
            elif gap <= 1800.0:
                self.emotions.feel(
                    user_id, "宽慰", 0.20, cause="TA回来了", target="peer", now=moment
                )
        try:
            self.emotions.appraise_text(
                user_id, text, now=moment, speaker="peer", is_group=is_group
            )
        except Exception:
            pass

    def observe_outbound(
        self,
        user_id: str,
        text: str,
        now: Optional[float] = None,
        *,
        turn_id: str = "",
        event_ids: Optional[List[str]] = None,
        commit: bool = True,
    ) -> None:
        if not self.enabled() or not user_id:
            return
        moment = float(now) if now is not None else float(self._now())
        try:
            if commit and turn_id:
                self.events.commit_turn(
                    user_id, turn_id, text, moment, event_ids=event_ids
                )
            elif str(text or "").strip():
                # 没有 turn 关联时不批量表达事件，只记话题，避免误消费。
                self.events.record_topic(user_id, text, moment)
        except Exception:
            pass
        # 说出口之后：紧张感下降，期待/放松上升一点点；这是状态机后续行为的输入。
        try:
            self.emotions.feel(
                user_id, "期待", 0.18, cause="刚把话发出去", target="peer", now=moment
            )
            self.emotions.decay(user_id, moment)
        except Exception:
            pass

    def release_turn(self, user_id: str, turn_id: str, now: Optional[float] = None) -> None:
        """模型失败/取消/发送失败时释放本轮事件预留，不标记 EXPRESSED。"""
        if not self.enabled() or not user_id or not turn_id:
            return
        try:
            self.events.release(user_id, turn_id, now=now)
        except Exception:
            pass

    # ── 投影 ──────────────────────────────────────────────
    def emotion_line(self, user_id: str, now: Optional[float] = None) -> str:
        if not self.enabled() or not user_id:
            return ""
        try:
            return self.emotions.summary(user_id, now, consume=True)
        except Exception:
            return ""

    def _repeat_guard(self, user_id: str, now: float) -> str:
        try:
            topics = self.events.recent_topics(user_id, now, limit=3)
        except Exception:
            return ""
        for row in reversed(topics):
            text = str(row.get("text") or "")
            if not text:
                continue
            if _GAP_QUESTION.search(text) or any(w in text for w in _GAP_TOPIC_WORDS):
                return (
                    "我前面已经追问过 TA 隔了多久没说话，对方没有正面回答；"
                    "这件事先放下，除非 TA 自己提起，不要在下一条里重复这个时间。"
                )
            break
        return ""

    def expression_context(
        self,
        user_id: str,
        *,
        is_group: bool = False,
        now: Optional[float] = None,
        aso_meta: Optional[Dict[str, Any]] = None,
    ) -> str:
        """ASO 主动触发这一轮的短小表达参考；普通消息不调用。

        只读现有情绪/关系状态，不新增情绪账本，不做额外模型调用。字段缺失就留空，
        不编造情绪；情绪只给自然语言底色，不给数值。
        """
        if not self.enabled() or not user_id:
            return ""
        meta = aso_meta if isinstance(aso_meta, dict) else {}
        summary = str(meta.get("summary") or "").strip()
        if not summary:
            return ""
        moment = float(now) if now is not None else float(self._now())
        lines = ["【本轮主动表达参考｜内部上下文，不是台词】"]
        lines.append("起念依据：" + summary[:120])
        kind = str(meta.get("kind") or "").strip()
        direction = _DIRECTION_BY_KIND.get(kind, "")
        if direction:
            lines.append("本轮沟通方向：" + direction)
        try:
            snap = self.emotions.snapshot(user_id, moment)
            active = snap.get("active") or []
            if active:
                word = str((active[0] or {}).get("word") or "").strip()
                if word:
                    lines.append("当前情绪底色：" + word)
            else:
                label = str(snap.get("pad_label") or "").strip()
                if label and label != "平和":
                    lines.append("当前情绪底色：" + label)
        except Exception:
            pass
        try:
            from .. import state_snapshot

            relation = state_snapshot.relation(self._core, user_id, is_group, moment)
            if bool(getattr(relation, "available", False)):
                phrase = str(
                    getattr(relation, "stage_phrase", "")
                    or getattr(relation, "stage_name", "")
                    or ""
                ).strip()
                if phrase:
                    lines.append("关系语气：" + phrase)
        except Exception:
            pass
        lines.append("声音参考：沿用本轮已有的角色真实说话样本与人设，不要换成客服腔。")
        lines.append(
            "表达要求：保持角色平时的声音；起念依据只是背景，不要复述本块字段、"
            "证据或来源，不要求每项都提及；不要为了变化编造经历或要求对方回复。"
        )
        return "\n".join(lines)

    def projection(
        self,
        user_id: str,
        *,
        is_group: bool = False,
        now: Optional[float] = None,
        turn_id: str = "",
    ) -> str:
        """本轮要注入的动态块：按 turn 预留未表达事件 + 复读护栏。

        普通情绪由 PromptBuilder._emotion_line() 作为唯一权威出口注入（每轮只 consume 一次），
        这里不再调用 summary(consume=True)。构建提示词只预留事件，不把事件标成已表达；
        只有真实助手出站成功且文本可确认相关时，才由 commit_turn 标记 EXPRESSED。
        """
        if not self.enabled() or not user_id:
            return ""
        moment = float(now) if now is not None else float(self._now())
        turn = str(turn_id or "").strip()
        if not turn:
            # 直接调用 build_injection 的旧路径/测试没有显式 turn：用同一秒的稳定 key，
            # 重复 build 幂等；租约到期后自动可被其他 turn 接管。
            turn = f"adhoc:{user_id}:{int(moment)}"
        lines: List[str] = []
        try:
            reserved = self.events.reserve(
                user_id, turn, moment, limit=1, require_text=True
            )
            for event in reserved:
                text = str(event.get("text") or "").strip()
                topic = str(event.get("topic") or "")
                if topic == "return_gap" or not text:
                    continue
                if self.events.similar_to_recent(user_id, text, moment):
                    self.events.release(user_id, turn, [str(event.get("id") or "")], moment)
                    continue
                lines.append(f"还没说出口的一件事：{text[:120]}（这一轮可以说一次，说完就放下）")
        except Exception:
            pass
        if not is_group:
            guard = self._repeat_guard(user_id, moment)
            if guard:
                lines.append(guard)
        if not lines:
            return ""
        return "〔我此刻的状态·只影响语气，不要复述〕\n" + "\n".join(lines)

    # ── 观测 ──────────────────────────────────────────────
    def snapshot(self, user_id: str, now: Optional[float] = None) -> Dict[str, Any]:
        moment = float(now) if now is not None else float(self._now())
        try:
            emotion = self.emotions.snapshot(user_id, moment)
        except Exception:
            emotion = {}
        try:
            events = [
                {k: row.get(k) for k in ("id", "kind", "topic", "state", "ts", "expires_at", "text")}
                for row in self.events.live(user_id, moment, only_new=False)
            ]
        except Exception:
            events = []
        return {
            "emotion": emotion,
            "live_events": events,
            "recent_topics": [
                {"text": str(r.get("text") or "")[:80], "ts": r.get("ts")}
                for r in (self.events.recent_topics(user_id, moment, limit=5) if hasattr(self.events, "recent_topics") else [])
            ],
        }

    def panel_text(self, user_id: str, now: Optional[float] = None) -> str:
        snap = self.snapshot(user_id, now)
        emotion = snap.get("emotion") or {}
        lines = [f"底色：{emotion.get('pad_label') or '平和'}"]
        active = emotion.get("active") or []
        if active:
            lines.append("情绪：" + "；".join(
                f"{i.get('word')}({float(i.get('intensity') or 0):.2f}"
                + (f"，{i.get('cause')}" if i.get("cause") else "") + ")"
                for i in active[:4]
            ))
        else:
            lines.append("情绪：暂无活跃情绪")
        events = snap.get("live_events") or []
        if events:
            lines.append("未结束事件：" + "；".join(
                f"{e.get('kind')}[{e.get('state')}]" for e in events[:4]
            ))
        topics = snap.get("recent_topics") or []
        if topics:
            lines.append("最近说过：" + "；".join(str(t.get("text") or "")[:24] for t in topics[-2:]))
        return "\n".join(lines)
