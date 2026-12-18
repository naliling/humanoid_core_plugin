"""情绪本体与动力学（Mind Runtime）。

这一层不是「从表里挑一句台词」：它维护每个联系人的背景情绪（PAD）、
带原因与对象的离散情绪实例，以及随时间衰减/合并/被抑制的演化。
注入只给一句「此刻主导情绪 + 原因」，行为由情绪驱动的状态机消费。
"""

from __future__ import annotations

import math
import re
import time
from typing import Any, Dict, List, Optional, Tuple

# 家族先验：(愉悦 P, 唤醒 A, 掌控 D, 半衰期小时)
FAMILY_PRIORS: Dict[str, Tuple[float, float, float, float]] = {
    "joy": (0.85, 0.55, 0.35, 3.0),
    "gratitude": (0.65, 0.30, 0.10, 4.5),
    "calm": (0.50, -0.35, 0.20, 6.0),
    "hope": (0.55, 0.45, 0.30, 5.0),
    "curiosity": (0.40, 0.55, 0.15, 2.5),
    "affection": (0.75, 0.40, 0.00, 8.0),
    "shy": (0.20, 0.50, -0.30, 2.0),
    "social_anxiety": (-0.30, 0.55, -0.40, 2.0),
    "fear": (-0.65, 0.75, -0.55, 1.5),
    "sadness": (-0.60, -0.20, -0.35, 6.0),
    "anger": (-0.50, 0.65, 0.40, 3.0),
    "shame": (-0.45, 0.35, -0.50, 3.0),
}

# 用户列出的 100 个情绪词，按家族归组。
FAMILY_WORDS: Dict[str, Tuple[str, ...]] = {
    "joy": (
        "喜悦", "快乐", "兴奋", "激动", "欣喜", "欣慰", "满足", "幸福", "甜蜜",
    ),
    "gratitude": (
        "感激", "感动", "温暖", "安心", "宽慰", "慈悲", "怜悯", "同情", "温柔", "柔情",
    ),
    "calm": (
        "平静", "放松", "舒适", "惬意", "坦然", "释然", "轻松", "踏实", "专注", "投入", "充实",
    ),
    "hope": (
        "希望", "期待", "憧憬", "乐观", "自信", "自豪", "骄傲", "得意",
    ),
    "curiosity": (
        "好奇", "兴趣", "惊喜", "惊艳", "赞叹", "敬佩", "崇拜", "欣赏",
    ),
    "affection": (
        "喜爱", "爱慕", "依恋", "亲密", "信任", "归属", "认同", "接纳", "包容",
    ),
    "shy": ("羞涩", "害羞", "腼腆"),
    "social_anxiety": (
        "尴尬", "局促", "紧张", "焦虑", "担忧", "忧虑", "不安", "恐慌",
    ),
    "fear": (
        "恐惧", "害怕", "惊恐", "惊吓", "畏惧", "胆怯", "慌张", "慌乱", "无助",
    ),
    "sadness": (
        "绝望", "悲伤", "难过", "伤心", "痛苦", "心痛", "心碎", "失落", "沮丧",
        "消沉", "低落", "郁闷",
    ),
    "anger": (
        "烦躁", "烦闷", "恼怒", "生气", "愤怒", "暴怒", "憎恨", "厌恶", "反感", "嫉妒", "羡慕",
    ),
    "shame": ("羞愧", "内疚"),
}

ONTOLOGY: Dict[str, Tuple[str, float, float, float, float]] = {}
for _family, _words in FAMILY_WORDS.items():
    _p, _a, _d, _hl = FAMILY_PRIORS[_family]
    for _word in _words:
        ONTOLOGY[_word] = (_family, _p, _a, _d, _hl)

# 校验：本体必须覆盖用户点名的全部词。
REQUIRED_WORDS = (
    "喜悦 快乐 兴奋 激动 欣喜 欣慰 满足 幸福 甜蜜 感激 感动 温暖 安心 平静 放松 舒适 惬意 "
    "坦然 释然 轻松 希望 期待 憧憬 乐观 自信 自豪 骄傲 得意 充实 踏实 专注 投入 好奇 兴趣 "
    "惊喜 惊艳 赞叹 敬佩 崇拜 欣赏 喜爱 爱慕 依恋 亲密 信任 归属 认同 接纳 包容 宽慰 慈悲 "
    "怜悯 同情 温柔 柔情 羞涩 害羞 腼腆 尴尬 局促 紧张 焦虑 担忧 忧虑 不安 恐慌 恐惧 害怕 "
    "惊恐 惊吓 畏惧 胆怯 慌张 慌乱 无助 绝望 悲伤 难过 伤心 痛苦 心痛 心碎 失落 沮丧 消沉 "
    "低落 郁闷 烦躁 烦闷 恼怒 生气 愤怒 暴怒 憎恨 厌恶 反感 嫉妒 羡慕 羞愧 内疚"
).split()
MISSING_WORDS = [w for w in REQUIRED_WORDS if w not in ONTOLOGY]

DEFAULT_PAD = (0.10, 0.00, 0.05)
MAX_ACTIVE = 12
MIN_INTENSITY = 0.05
PAD_HALF_LIFE_HOURS = 3.0


def _clamp(value: float, low: float, high: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return low
    if out != out:  # NaN
        return low
    return max(low, min(high, out))


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def family_of(word: str) -> str:
    row = ONTOLOGY.get(str(word or "").strip())
    return row[0] if row else "calm"


def prior_of(word: str) -> Tuple[float, float, float, float]:
    return ONTOLOGY.get(str(word or "").strip(), ("calm", *DEFAULT_PAD, 4.0))


# 强度词边界集中定义：<0.30 隐约 / <0.60 明显 / >=0.60 很强。
STRENGTH_WORDS: Tuple[Tuple[float, str], ...] = (
    (0.30, "隐约"),
    (0.60, "明显"),
    (float("inf"), "很强"),
)


def strength_word(intensity: float) -> str:
    value = _clamp(intensity, 0.0, 1.0)
    for upper, word in STRENGTH_WORDS:
        if value < upper:
            return word
    return STRENGTH_WORDS[-1][1]


class EmotionRuntime:
    """每个联系人一份情绪状态，存在 RoleScope 的 user 键 ``mind_emotion`` 里。"""

    KEY = "mind_emotion"

    def __init__(self, scope: Any, now_fn: Any = None) -> None:
        self._scope = scope
        self._now = now_fn or time.time

    # ── 存取 ──────────────────────────────────────────────
    def _default(self) -> Dict[str, Any]:
        return {
            "pad": list(DEFAULT_PAD),
            "active": [],
            "updated_at": 0.0,
            "last_injected": {"sig": "", "at": 0.0},
        }

    def _read(self, user_id: str, *, create: bool = False) -> Optional[Dict[str, Any]]:
        uid = str(user_id or "")
        if not uid:
            return None
        try:
            raw = self._scope.peek_user(uid, self.KEY, None)
        except Exception:
            raw = None
        if isinstance(raw, dict):
            data = self._default()
            data.update(raw)
            if not isinstance(data.get("pad"), list) or len(data["pad"]) != 3:
                data["pad"] = list(DEFAULT_PAD)
            if not isinstance(data.get("active"), list):
                data["active"] = []
            if not isinstance(data.get("last_injected"), dict):
                data["last_injected"] = {"sig": "", "at": 0.0}
            return data
        if not create:
            return None
        data = self._default()
        data["updated_at"] = _finite(self._now())
        self._write(uid, data)
        return data

    def _write(self, user_id: str, data: Dict[str, Any]) -> None:
        try:
            self._scope.set_user(str(user_id), self.KEY, data)
        except Exception:
            pass

    # ── 演化 ──────────────────────────────────────────────
    def decay(self, user_id: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        data = self._read(user_id)
        if data is None:
            return None
        moment = _finite(now, _finite(self._now()))
        last = _finite(data.get("updated_at"), moment)
        dt = max(0.0, moment - last)
        if dt > 0:
            active: List[Dict[str, Any]] = []
            for item in data.get("active") or []:
                if not isinstance(item, dict):
                    continue
                word = str(item.get("word") or "")
                if word not in ONTOLOGY:
                    continue
                half = prior_of(word)[4]
                intensity = _finite(item.get("intensity"), 0.0) * (0.5 ** (dt / (max(0.1, half) * 3600.0)))
                if intensity >= MIN_INTENSITY:
                    item = dict(item)
                    item["intensity"] = round(intensity, 3)
                    active.append(item)
            active.sort(key=lambda r: -_finite(r.get("intensity"), 0.0))
            data["active"] = active[:MAX_ACTIVE]
            pad = data.get("pad") or list(DEFAULT_PAD)
            relax = 0.5 ** (dt / (PAD_HALF_LIFE_HOURS * 3600.0))
            data["pad"] = [
                round(DEFAULT_PAD[i] + (_finite(pad[i], DEFAULT_PAD[i]) - DEFAULT_PAD[i]) * relax, 4)
                for i in range(3)
            ]
            data["updated_at"] = moment
            self._write(user_id, data)
        return data

    def feel(
        self,
        user_id: str,
        word: str,
        intensity: float = 0.5,
        *,
        cause: str = "",
        target: str = "",
        now: Optional[float] = None,
    ) -> None:
        word = str(word or "").strip()
        if word not in ONTOLOGY:
            return
        moment = _finite(now, _finite(self._now()))
        data = self.decay(user_id, moment) or self._read(user_id, create=True)
        if data is None:
            return
        intensity = _clamp(intensity, 0.0, 1.0)
        if intensity <= 0:
            return
        active = [dict(item) for item in data.get("active") or [] if isinstance(item, dict)]
        merged = False
        for item in active:
            if str(item.get("word") or "") == word:
                item["intensity"] = round(min(1.0, _finite(item.get("intensity"), 0.0) + intensity * 0.6), 3)
                item["at"] = moment
                if cause:
                    item["cause"] = str(cause)[:60]
                if target:
                    item["target"] = str(target)[:60]
                merged = True
                break
        if not merged:
            active.append({
                "word": word,
                "intensity": round(intensity, 3),
                "cause": str(cause or "")[:60],
                "target": str(target or "")[:60],
                "at": moment,
            })
        # 相反效价的情绪互相压制（不是删除，按比例压低）。
        _family, p, a, d, _hl = ONTOLOGY[word]
        for item in active:
            other = str(item.get("word") or "")
            if other == word or other not in ONTOLOGY:
                continue
            _f2, p2, _a2, _d2, _h2 = ONTOLOGY[other]
            if (p > 0 and p2 < 0) or (p < 0 and p2 > 0):
                item["intensity"] = round(max(0.0, _finite(item.get("intensity"), 0.0) * 0.85), 3)
        active = [i for i in active if _finite(i.get("intensity"), 0.0) >= MIN_INTENSITY]
        active.sort(key=lambda r: -_finite(r.get("intensity"), 0.0))
        data["active"] = active[:MAX_ACTIVE]
        pad = data.get("pad") or list(DEFAULT_PAD)
        weight = min(0.35, 0.08 + intensity * 0.25)
        data["pad"] = [
            round(_clamp(_finite(pad[i], DEFAULT_PAD[i]) * (1 - weight) + (p, a, d)[i] * weight, -1.0, 1.0), 4)
            for i in range(3)
        ]
        data["updated_at"] = moment
        self._write(user_id, data)

    # ── 事件评价（本地词表） ───────────────────────────────
    _PRAISE = ("谢谢", "喜欢你", "爱你", "想你", "抱抱", "辛苦", "厉害", "可爱", "乖", "真好", "佩服")
    _APOLOGY = ("对不起", "抱歉", "不好意思", "我的错", "别生气")
    _REJECT = ("讨厌", "烦死", "滚", "闭嘴", "别烦", "不想理", "烦人", "垃圾")
    _CARE = ("在吗", "怎么了", "还好吗", "你还好吗", "想你了", "注意身体", "早点睡")

    def appraise_text(
        self,
        user_id: str,
        text: str,
        *,
        now: Optional[float] = None,
        speaker: str = "peer",
        is_group: bool = False,
    ) -> List[str]:
        """把一句话粗评成情绪触发；返回触发的情绪词。"""
        body = str(text or "")
        if not body:
            return []
        moment = _finite(now, _finite(self._now()))
        fired: List[str] = []
        if any(w in body for w in self._PRAISE):
            fired.append("欣喜")
            self.feel(user_id, "感激", 0.45, cause="TA的话", target=speaker, now=moment)
        if any(w in body for w in self._APOLOGY):
            fired.append("宽慰")
            self.feel(user_id, "释然", 0.4, cause="TA道歉了", target=speaker, now=moment)
        if any(w in body for w in self._REJECT):
            fired.append("难过")
            self.feel(user_id, "失落", 0.5, cause="TA的话有点伤人", target=speaker, now=moment)
            self.feel(user_id, "委屈", 0.35, cause="被冷落", target=speaker, now=moment)
        if any(w in body for w in self._CARE):
            fired.append("期待")
            self.feel(user_id, "期待", 0.4, cause="TA主动关心", target=speaker, now=moment)
        if "?" in body or "？" in body:
            fired.append("好奇")
            self.feel(user_id, "好奇", 0.2, cause="TA在问问题", target=speaker, now=moment)
        if is_group:
            # 群聊里对陌生人的情绪强度压到很低，避免背景流量把情绪刷满。
            for item in (self._read(user_id) or {}).get("active") or []:
                if isinstance(item, dict):
                    item["intensity"] = round(_finite(item.get("intensity"), 0.0) * 0.7, 3)
            data = self._read(user_id)
            if data is not None:
                self._write(user_id, data)
        return fired

    # ── 读出 ──────────────────────────────────────────────
    def top(self, user_id: str, now: Optional[float] = None, limit: int = 3) -> List[Dict[str, Any]]:
        data = self.decay(user_id, now)
        if not data:
            return []
        out = []
        for item in data.get("active") or []:
            if isinstance(item, dict) and str(item.get("word") or "") in ONTOLOGY:
                out.append(dict(item))
        out.sort(key=lambda r: -_finite(r.get("intensity"), 0.0))
        return out[: max(1, limit)]

    def pad_label(self, user_id: str, now: Optional[float] = None) -> str:
        data = self.decay(user_id, now)
        pad = (data or {}).get("pad") or list(DEFAULT_PAD)
        p, a, d = (_finite(pad[i], DEFAULT_PAD[i]) for i in range(3))
        if p > 0.25 and a > 0.25:
            return "心情不错"
        if p > 0.2:
            return "平静偏暖"
        if p < -0.3 and a > 0.3:
            return "烦躁不安"
        if p < -0.25:
            return "有点低落"
        if a < -0.2:
            return "懒懒的"
        return "平和"

    def summary(self, user_id: str, now: Optional[float] = None, *, consume: bool = False) -> str:
        """给注入用的短句；同一签名在 10 分钟内不重复推送。"""
        data = self.decay(user_id, now)
        if not data:
            return ""
        top = self.top(user_id, now, limit=2)
        moment = _finite(now, _finite(self._now()))
        parts = []
        for item in top:
            word = str(item.get("word") or "")
            intensity = _finite(item.get("intensity"), 0.0)
            cause = re.sub(r"\d+\.\d+|%", "", str(item.get("cause") or "").strip()).strip()
            piece = f"{strength_word(intensity)}{word}"
            if cause:
                piece += f"（因为{cause[:24]}）"
            parts.append(piece)
        if not parts:
            return ""
        text = "；".join(parts)
        sig = "|".join(f"{str(i.get('word'))}:{round(_finite(i.get('intensity'), 0.0), 2)}" for i in top)
        last = data.get("last_injected") if isinstance(data.get("last_injected"), dict) else {}
        if consume:
            if str(last.get("sig") or "") == sig and moment - _finite(last.get("at"), 0.0) < 600.0:
                return ""
            data["last_injected"] = {"sig": sig, "at": moment}
            self._write(user_id, data)
        return f"此刻心里{text}；这只是底色，不要把它当台词念出来"

    def snapshot(self, user_id: str, now: Optional[float] = None) -> Dict[str, Any]:
        data = self.decay(user_id, now) or self._default()
        return {
            "pad": list(data.get("pad") or DEFAULT_PAD),
            "pad_label": self.pad_label(user_id, now),
            "active": self.top(user_id, now, limit=6),
            "updated_at": _finite(data.get("updated_at"), 0.0),
        }

    def reset(self, user_id: str) -> None:
        self._write(user_id, self._default())
