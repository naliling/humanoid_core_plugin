"""ccb ↔ intimate 桥接层：全场唯一知道两边存在的地方。

分工（这条分工是硬边界，改动前先想清楚它破坏了什么）：

- `ccb` 回答「能不能、允不允许、到哪一档」——准入、同意六态、年龄与乱伦硬闸、
  拒绝冷却、事后护理、姿势体位、深度、每日次数。
- `intimate`（`services/intimate/climax.py`、`traits.py`）回答「场上现在有多热、
  谁先到、还有多少力气、哪几处是软肋」——纯场内数值，不知道自己被谁调用。

本条桥只做单向翻译：ccb 的判定结果 → intimate 的入参。intimate 永远不会反向读 ccb，
所以把 intimate 摘掉时 ccb 仍然完整可用（`enabled=False` 就回到旧行为）。

状态键沿用对方的 `desire_traits` / `desire_climax`，写在我们的 user_state 里；
同名的好处是从 fish_heart 迁过来的存档可以直接接上。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

from . import ccb
from .services.intimate import climax, traits

TRAITS_KEY = traits.STATE_KEY      # "desire_traits"
CLIMAX_KEY = climax.STATE_KEY      # "desire_climax"

#: 动作档位：ccb 的 detect_action 数的是「强动作词」个数，可能到 5 以上；
#: intimate 的 action_tier 只认 0-4（4 是「深层推进」）。这里夹到 4。
ACTION_TIER_MAX = 4


def _num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out:      # NaN
        return default
    return out


def enabled(config: Any) -> bool:
    """intimate 这一侧的主开关；与 ccb 的开关分开，可以只开一边。"""
    return bool(getattr(config, "intimate_enabled", False))


def pace_of(config: Any) -> str:
    """当前节奏。`instant` 必须另外确认过才生效——那一档的体验强度
    与其它三档不在同一量级，配置里手滑选到不该直接变成「一碰就到」。"""
    raw = getattr(config, "intimate_pace", climax.PACE_NORMAL)
    pace = climax.normalize_pace(raw)
    if pace == climax.PACE_INSTANT and not bool(getattr(config, "intimate_pace_instant", False)):
        return climax.PACE_NORMAL
    return pace


def traits_allowed(config: Any) -> bool:
    return bool(getattr(config, "intimate_traits_enabled", True))


# ─── 从 ccb 侧读事实 ──────────────────────────────────────────

def scene_active(user_state: Dict[str, Any]) -> bool:
    """这一轮是不是真的在场景里：只信 ccb 的同意状态，不信字数。"""
    if not isinstance(user_state, dict):
        return False
    return ccb.consent_state(user_state) >= ccb.CONSENT_ACTIVE


#: 强度分档用的动作词表。ccb 的 `_ACTION_WORDS` 是「有没有动作」的**布尔**判据
#: （抱紧和贴近数出来都是 1），拿它当档位会让「深入」和「摸一下」同档。
#: 这里自己按深入程度重排：light 是轻亲昵，deep 是深层推进。
#: 轻亲昵。刻意不用轻「吻」——它是故意的双关陷阱：「吻你」「一边动一边吻你」
#: 都要算轻，但单字轻匹配会在「口吻」这类词上误触，详见 ccb 的 _KISS_WEN。
TIER_LIGHT_WORDS = ("抱紧", "抱住", "搂住", "亲上", "亲吻", "吻上", "吻住", "贴紧", "缠住", "勾住", "牵手", "贴着")
TIER_MID_WORDS = ("抚摸", "摸上", "抓住", "拉住", "蹭", "含住", "\u8214", "咬住", "褪下", "脱掉", "扯开", "套上", "伸进去", "分开腿")
#: 深层推进。「再深一点」也是推进——只收「深入 / 推进」会把它漏成 0 档。
TIER_DEEP_WORDS = ("\u9876\u8fdb", "\u649e\u8fdb", "深入", "推进", "进入", "进到", "跨坐", "骑上", "骑在", "坐上", "压在", "按在", "按住", "推倒", "深一点", "更深")


#: 「吻」单字的负向断言：排除「口吻」「吻合」这类合成词（与 ccb 的排除表同一思路，
#: 但这里没有现成常量可复用，所以就地定义）。
_KISS = re.compile(r"(?<!口)吻(?!合)")


def _hits(text: str, words: tuple) -> int:
    n = 0
    for w in words:
        idx = text.find(w)
        if idx >= 0 and not ccb._negated(text, idx):   # noqa: SLF001 —— 复用它的否定窗口
            n += 1
    return n


def action_tier(text: str) -> int:
    """这一轮他的动作强度 0-4。

    0 = 纯说话；1 = 轻亲昵（抱、吻、贴）；2 = 有明确触碰但没进入；
    3 = 强触碰 / 贴近到位；4 = 深层推进。否定句不算任何一档。
    """
    s = str(text or "")
    if not s.strip():
        return 0
    if _KISS.search(s):
        light_extra = 1
    else:
        light_extra = 0
    deep = _hits(s, TIER_DEEP_WORDS)
    mid = _hits(s, TIER_MID_WORDS)
    light = _hits(s, TIER_LIGHT_WORDS) + light_extra
    if deep:
        return 4
    if mid and light:
        return 3
    if mid:
        return 2
    if light:
        return 1
    return 0


def _affection(user_state: Dict[str, Any], profile: Dict[str, Any]) -> float:
    for src, key in ((profile, "affection"), (user_state, "ccb_affection")):
        if isinstance(src, dict) and key in src:
            return max(0.0, min(100.0, _num(src.get(key), 0.0)))
    return 0.0


def global_desire(user_state: Dict[str, Any], profile: Dict[str, Any]) -> float:
    """把「她多想要」折算成 intimate 认的那条线（0-100）。

    刻意不用 ccb 的亲近欲绝对值：两边量程不同（ccb 是 0-50，intimate 是 0-100），
    直接传会让阈值全错。这里只按好感与亲近欲的相对位置给一个门内的下限，
    保证「场景真的在推进」这件事由 ccb 判，数值只决定场内起步的热度。
    """
    aff = _affection(user_state, profile)
    lib = max(0.0, min(ccb.LIBIDO_MAX, _num(profile.get("libido"), 0.0)))
    lib_ratio = lib / ccb.LIBIDO_MAX if ccb.LIBIDO_MAX else 0.0
    return max(0.0, min(100.0, 45.0 + aff * 0.25 + lib_ratio * 20.0))


def unsatisfied(user_state: Dict[str, Any], now: float) -> bool:
    """期待亲近：ccb 满意度压在到顶线以下，且不在事后护理期里。

    读的都是 ccb 自己的键：`ccb_satisfy`（场景里累积，到顶算收场）与
    `ccb_aftercare_until`（余韵期）。余韵期里她还"刚被满足过"，不算不满。
    """
    satisfy = _num(user_state.get("ccb_satisfy"), 0.0)
    if satisfy >= ccb.CCB_SATISFY_FULL:
        return False
    if _num(user_state.get("ccb_aftercare_until"), 0.0) > now:
        return False
    return True


def dominance_of(
    *,
    persona_prompt: str,
    aggression: float,
    relstage_index: int,
    affection: float,
) -> float:
    return ccb.dominance(
        persona_prompt=persona_prompt,
        aggression=aggression,
        relstage_index=relstage_index,
        affection=affection,
    )


# ─── 推进一轮 ────────────────────────────────────────────────

def advance(
    user_state: Dict[str, Any],
    *,
    text: str,
    now: float,
    config: Any,
    persona_prompt: str = "",
    affection: float = 0.0,
    aggression: float = 0.0,
    relstage_index: int = 0,
    fatigue: float = 0.0,
    tired_sleep: bool = False,
    owner_climax: bool = False,
    rng: Any = None,
) -> Dict[str, Any]:
    """推进一轮场内状态，返回本轮事件。

    三条硬闸在这里一次性把住，任何一条不满足就直接返回空事件、不写状态：

    1. intimate 总开关没开；
    2. ccb 侧同意状态没到 CONSENT_ACTIVE（这是唯一同意来源）；
    3. ccb 场景已经因闲置/间隔过期。
    """
    if not isinstance(user_state, dict):
        return {}
    if not enabled(config):
        return {}
    if not scene_active(user_state):
        return {}
    activity_at = _num(user_state.get("ccb_activity_at"), 0.0) or _num(user_state.get("ccb_last_at"), 0.0)
    if ccb.scene_idle_expired(last_at=activity_at, now=now):
        return {}

    pace = pace_of(config)
    cstate = climax.ensure_state(user_state)
    tier = action_tier(text)

    # 亲密偏好：只有开关开着才参与，抽定后跨轮保持（状态在 traits 自己那侧）
    t_lvl = 0
    t_cat = ""
    t_tactile: Optional[bool] = None
    if traits_allowed(config):
        # 人格/全局指定的偏好：填了就压过自动抽定，空串按人格自动抽。
        tstate = traits.ensure_traits(
            user_state,
            global_custom_spec=str(getattr(config, "intimate_traits_spec", "") or ""),
        )
        hits = traits.match_traits(
            list(tstate.get("traits") or []),
            text,
            text,
            limit=traits.MAX_TRAIT_HITS_PER_TURN,
        )
        if hits:
            first = hits[0]
            t_lvl = int(first.get("level") or first.get("scene_level") or 1)
            t_cat = str(first.get("category") or "")
            t_tactile = first.get("category") == traits.CATEGORY_TACTILE

    dom = dominance_of(
        persona_prompt=persona_prompt,
        aggression=aggression,
        relstage_index=relstage_index,
        affection=affection,
    )

    return climax.advance_on_user_turn(
        cstate,
        now_ts=now,
        action_tier=tier,
        reactive=dom >= ccb.CCB_DOMINANCE_ACTIVE,
        trait_level=t_lvl,
        trait_category=t_cat,
        trait_tactile=t_tactile,
        global_desire=global_desire(user_state, {"affection": affection, "libido": _num(user_state.get("ccb_libido"), 0.0)}),
        unsatisfied=unsatisfied(user_state, now),
        pace=pace,
        owner_climax=owner_climax,
        base_fatigue=fatigue,
        tired_sleep=tired_sleep,
        rng=rng,
    )


# ─── 提示词与状态 ────────────────────────────────────────────

def prompt_hint(user_state: Dict[str, Any], event: Dict[str, Any], *, pace: str,
                adapt_fn=None) -> str:
    """把本轮事件翻成一句身体反应提示；没事件就返回空串。"""
    if not isinstance(event, dict):
        return ""
    phase = str(event.get("event") or "")
    if not phase or phase == "none":
        return ""
    return climax.build_prompt_hint(
        phase,
        climax_count=int(event.get("climax_count") or 0),
        arousal=_num(event.get("arousal"), 0.0),
        continued_in_afterglow=bool(event.get("continued_in_afterglow")),
        pace=pace,
        rematch_active=bool(event.get("rematch_active")),
        rematch_triggered=bool(event.get("rematch_triggered")),
        rematch_broken=bool(event.get("rematch_broken")),
        fish_wants_more=bool(event.get("fish_wants_more")),
        together=bool(event.get("together")),
        exhausted=bool(event.get("exhausted")),
        stamina_tier=str(event.get("stamina_tier") or "high"),
        adapt_fn=adapt_fn,
    )


def status_lines(user_state: Dict[str, Any], *, config: Any, scene_is_active: bool,
                 adapt_fn=None) -> list:
    """「/亲密状态」的定性摘要。只给档位，不给兴奋度百分数。"""
    if not isinstance(user_state, dict):
        return []
    cstate = user_state.get(CLIMAX_KEY)
    if not isinstance(cstate, dict):
        cstate = None
    lines = climax.format_status_lines(
        cstate,
        enabled=enabled(config),
        awakened=scene_is_active,
        scene_active=scene_is_active,
        pace=pace_of(config),
    )
    if adapt_fn is not None:
        lines = [adapt_fn(x) for x in lines]
    return lines


def reset(user_state: Dict[str, Any]) -> None:
    """收场/暂停/冷静期时清场内临时状态。"""
    if not isinstance(user_state, dict):
        return
    cstate = user_state.get(CLIMAX_KEY)
    if isinstance(cstate, dict):
        climax.reset_state(cstate)
