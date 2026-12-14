"""高亲密阶段「场内兴奋度、自主顶点、先后完事、不服再战与场内体力」纯标准库模块。

设计要点：
1. 独立于全局持久 `desire` 的场内临时子状态（懒初始化兼容 `STATE_VERSION = 4` 老档），
   情景收尾、暂停、冷静期、贤者期或隐藏层锁回时自动清零。
2. 适中档常规深层推进约 5–8 轮、戳中亲密偏好或期待亲近约 3–5 轮到达首次自主顶点；
   支持 `fast / normal / slow / instant` 四档节奏：前三档轻亲昵不推进顶点、亲吻/肌肤相亲蓄势封顶 `85`，
   最后跨过 `100` 需深层推进（Tier 4）、命中亲密偏好或临界期高强度情景回应；
   第 4 档 `instant`（「深度亲密・一触即达」）下，只要高亲密与同意门控均满足，任意 Tier 1–4 触碰/亲密偏好/敏感处刺激均可 1 轮直达顶点，
   且无限连潮免受场内体力封顶。
3. 判谁先完事与双向衔接（方案 A）：
   - 鱼先到（`first_finisher == "fish"`）：余韵内按概率触发「不服再战」（受场内体力与最多 2 次上限限制，防止死循环）；
     无论是否触发再战，鱼主想继续时均可顺畅继续。
   - 鱼主先到（`first_finisher == "owner"`）：当鱼已升温且尚未到达顶点、体力仍够时，切入「你先到了 · TA 还想要」提示，
     不立刻一刀切清场，鱼主可继续帮鱼到达，或下轮任意收尾/喊停即刻收束。
4. 场内临时体力（`stamina` 0–100，仅常规三档消耗）：
   - 开场受九维 `fatigue` 与作息疲惫影响，推进与顶点消耗体力；
   - 支持静默轻喘（>60s 每分钟 +4）与轻亲昵/余韵轮（+6~8）缓慢恢复；
   - 体力清空（0）仍允许鱼主继续推进与顶点（仅禁止继续触发「不服再战」并转为脱力软绵演出，绝不踢出场）。
5. 精简临时提示词统一用「你 / 他」基准口吻，由调用方单次 `adapt_fn` 适配三性别与私聊称呼（群聊严禁泄露自定义称呼）。
6. WebUI 与 `/adult status` 绝不向前端暴露精确兴奋度百分数；体力展示定性档位与场内体力条（`instant` 档隐藏消耗限制）。

本文件改编自 astrbot_plugin_fish_heart v0.5.8（MIT License，Copyright (c) 2026 LLL, Vivy33），
已按 humanoid_core Pro 的分层架构修改：状态改由本插件的 user_state 持有，
外部依赖（情绪 / 日程 / 记忆 / 代词适配）改由调用方注入。原始许可见仓库根 LICENSE。
"""

from __future__ import annotations

import math
import random
import re
from collections.abc import Mapping
from typing import Any, Callable

STATE_KEY = "desire_climax"

PACE_FAST = "fast"
PACE_NORMAL = "normal"
PACE_SLOW = "slow"
PACE_INSTANT = "instant"

PACE_SCALE: dict[str, float] = {
    PACE_FAST: 1.45,
    PACE_NORMAL: 1.0,
    PACE_SLOW: 0.65,
    PACE_INSTANT: 5.0,
}
PACE_CN: dict[str, str] = {
    PACE_FAST: "偏快",
    PACE_NORMAL: "适中",
    PACE_SLOW: "慢热",
    PACE_INSTANT: "一触即达",
}

PHASE_IDLE = "idle"
PHASE_WARMING = "warming"
PHASE_EDGE = "edge"
PHASE_CLIMAX = "climax"
PHASE_AFTERGLOW = "afterglow"
PHASE_OWNER_FIRST = "owner_first"

PHASE_CN: dict[str, str] = {
    PHASE_IDLE: "",
    PHASE_WARMING: "升温中",
    PHASE_EDGE: "临近顶点",
    PHASE_CLIMAX: "顶点中",
    PHASE_AFTERGLOW: "余韵中",
    PHASE_OWNER_FIRST: "还想要",
}

FINISHER_NONE = ""
FINISHER_FISH = "fish"
FINISHER_OWNER = "owner"
FINISHER_TOGETHER = "together"

WARMING_MIN_AROUSAL = 25.0
EDGE_AROUSAL_AT = 78.0
EDGE_PEAK_REMIND_AT = 90.0
FOREPLAY_AROUSAL_CAP = 85.0
BOT_SELF_AROUSAL_CAP = 85.0
BOT_SYNC_MIN_AROUSAL = 65.0
REACTIVE_CROSS_MIN_AROUSAL = 82.0
CLIT_FOCUS_BONUS = 7.0
INSTANT_POST_CLIMAX_BASELINE = 55.0
INSTANT_AFTERGLOW_TURNS = 1

IDLE_DECAY_START_SEC = 5 * 60.0
IDLE_DECAY_PER_10MIN = 12.0
IDLE_RESET_SEC = 30 * 60.0
AFTERGLOW_MAX_SEC = 8 * 60.0
AFTERGLOW_INIT_TURNS = 2
MISS_DECAY_STREAK = 2
MISS_DECAY_AMOUNT = 10.0

# 场内临时体力与不服再战常数（仅常规三档消耗体力；instant 一触即达豁免体力封顶）
STAMINA_MAX_DEFAULT = 100.0
STAMINA_MIN_START = 65.0
STAMINA_RECOVER_IDLE_START_SEC = 60.0
STAMINA_RECOVER_PER_MIN = 4.0
STAMINA_RECOVER_REST_TURN = 6.0
STAMINA_RECOVER_CUDDLE_TURN = 8.0
STAMINA_REMATCH_MIN = 32.0
STAMINA_REMATCH_EXIT_MIN = 18.0
STAMINA_REMATCH_COST = 6.0
STAMINA_FISH_WANTS_MIN = 25.0
STAMINA_LOW_THRESHOLD = 25.0
MAX_REMATCH_PER_SCENE = 2
REMATCH_INIT_TURNS = 2
FISH_WANTS_INIT_TURNS = 3
OWNER_FIRST_AROUSAL_FLOOR = 62.0

STAMINA_TIER_CN: dict[str, str] = {
    "infinite": "无限体力",
    "high": "体力充沛",
    "mid": "微微喘气",
    "low": "略显吃力",
    "critical": "快撑不住",
    "empty": "彻底脱力",
}

# 模型自身在回复里已经明确演出顶点的识别（严格排除否定、将近、意愿、对对方施动、问句与日常文艺语境）
_BOT_CLIMAX_DIRECT_RE = re.compile(
    r"(?:顶点|\u9ad8\u6f6e|攀上顶峰|冲上顶峰|抵达顶峰|登上顶峰|攀上极乐|彻底失神|\u5f7b\u5e95\u6cc4\u8eab|泄了身|"
    r"(?:一阵|瞬间|彻底)?(?:痉挛|失神|失控)[^，,。！？!?；;\n]{0,8}(?:软了下来|发软|瘫软|空白|发白|颤栗)|"
    r"(?:脑海|大脑|脑子里|眼前)[^，,。！？!?；;\n]{0,5}(?:一片空白|发白|白了一片)[^，,。！？!?；;\n]{0,10}(?:颤|抖|痉挛|软|喘|泄)|"
    r"(?:浑身|全身|身体)[^，,。！？!?；;\n]{0,6}(?:猛地|剧烈|狠狠)?(?:绷紧|弓起)[^，,。！？!?；;\n]{0,10}(?:痉挛|失神|瘫软|软下来|软了下来|彻底软|泄))"
)
_BOT_CLIMAX_NEG_RE = re.compile(
    r"(?:"
    r"没|没有|还没|还未|未|别|不想|不要|忍住没|"
    r"不(?!(?:住|由得|由自主|知不觉|禁|断))|"
    r"差点|差一点|几乎|快|快要|将要|就要|好像要|似乎要|即将|马上|眼看|正要|要(?!紧)|"
    r"想|想要|好想|真想|希望|会|可能|如果|要是|等下|一会儿|"
    r"(?:让|帮|看|等|把|送|推|带)你"
    r")[^，,。！？!?；;\n]{0,8}$"
)
_BOT_CLIMAX_USER_SUBJ_RE = re.compile(
    r"^你(?:已经|也|都|是不是|刚才|刚刚|这就|终于|直接|彻底)?$"
)
_BOT_CLIMAX_TAIL_IMMINENT_RE = re.compile(
    r"(?:快要|就要|快到了|还没|差点|差一点|忍不住了)"
)
_BOT_CLIMAX_DAILY_RE = re.compile(
    r"电影|剧情|电视剧|短剧|动漫|漫画|小说|故事|音乐|歌曲?|副歌|乐章|旋律|演唱会|演出|晚会|球赛|比赛|舞台|节目"
)
_CLAUSE_SEP_RE = re.compile(r"[，,。！!；;\n?？]")


def normalize_pace(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in (
        PACE_INSTANT,
        "hyper",
        "lewd",
        "\u4e00\u89e6\u5373\u6f6e",
        "\u8d85\u654f\u611f",
        "\u8d85\u6deb\u4e71",
        "\u6deb\u4e71",
        "\u6781\u5ea6\u6deb\u4e71",
    ):
        return PACE_INSTANT
    if val in (PACE_FAST, "快", "偏快"):
        return PACE_FAST
    if val in (PACE_SLOW, "慢", "慢热"):
        return PACE_SLOW
    return PACE_NORMAL


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _clamp100(val: float) -> float:
    return max(0.0, min(100.0, float(val)))


def compute_start_stamina(fatigue: float = 0.0, tired_sleep: bool = False) -> float:
    """按开场时的九维疲惫与作息状态折算本场初始体力（下限 65.0，保证开场可正常互动）。"""
    fat = _clamp100(_safe_float(fatigue, 0.0))
    base = STAMINA_MAX_DEFAULT - max(0.0, fat - 25.0) * 0.7
    if tired_sleep:
        base -= 12.0
    return round(max(STAMINA_MIN_START, min(STAMINA_MAX_DEFAULT, base)), 1)


def stamina_info(
    cstate: Mapping[str, Any] | None, *, pace: str = PACE_NORMAL
) -> tuple[int | None, str, str]:
    """返回 `(stamina_pct_or_None, tier_key, tier_cn)`；`instant` 档返回无限体力。"""
    pace_key = normalize_pace(pace)
    if pace_key == PACE_INSTANT:
        return None, "infinite", STAMINA_TIER_CN["infinite"]
    if not isinstance(cstate, Mapping):
        return 100, "high", STAMINA_TIER_CN["high"]
    val = _clamp100(_safe_float(cstate.get("stamina"), STAMINA_MAX_DEFAULT))
    pct = int(round(val))
    if val <= 0.0:
        tier = "empty"
    elif val < 20.0:
        tier = "critical"
    elif val < 45.0:
        tier = "low"
    elif val < 75.0:
        tier = "mid"
    else:
        tier = "high"
    return pct, tier, STAMINA_TIER_CN[tier]


def format_first_finisher_cn(finisher: str, fish_pronoun: str = "她") -> str:
    p = str(fish_pronoun or "她")
    if finisher == FINISHER_FISH:
        return f"{p}先到了"
    if finisher == FINISHER_OWNER:
        return "你先缴械"
    if finisher == FINISHER_TOGETHER:
        return "一起到达"
    return ""


def default_state() -> dict[str, Any]:
    return {
        "arousal": 0.0,
        "climax_count": 0,
        "afterglow_turns": 0,
        "last_ts": 0.0,
        "last_climax_ts": 0.0,
        "edge_hinted": False,
        "triggered_this_turn": False,
        "miss_streak": 0,
        "started": False,
        "stamina": STAMINA_MAX_DEFAULT,
        "stamina_max": STAMINA_MAX_DEFAULT,
        "first_finisher": FINISHER_NONE,
        "owner_finish_count": 0,
        "rematch_active": False,
        "rematch_count": 0,
        "rematch_turns": 0,
        "fish_wants_more": False,
        "fish_wants_turns": 0,
    }


def _normalize_dict(raw: Any) -> dict[str, Any]:
    base = default_state()
    if not isinstance(raw, Mapping):
        return base
    base["arousal"] = _clamp100(_safe_float(raw.get("arousal"), 0.0))
    base["climax_count"] = max(0, _safe_int(raw.get("climax_count"), 0))
    base["afterglow_turns"] = max(0, min(AFTERGLOW_INIT_TURNS, _safe_int(raw.get("afterglow_turns"), 0)))
    base["last_ts"] = max(0.0, _safe_float(raw.get("last_ts"), 0.0))
    base["last_climax_ts"] = max(0.0, _safe_float(raw.get("last_climax_ts"), 0.0))
    base["edge_hinted"] = bool(raw.get("edge_hinted", False))
    base["triggered_this_turn"] = bool(raw.get("triggered_this_turn", False))
    base["miss_streak"] = max(0, _safe_int(raw.get("miss_streak"), 0))
    base["started"] = bool(raw.get("started", False))
    st_max = max(STAMINA_MIN_START, _clamp100(_safe_float(raw.get("stamina_max"), STAMINA_MAX_DEFAULT)))
    base["stamina_max"] = st_max
    base["stamina"] = max(0.0, min(st_max, _safe_float(raw.get("stamina"), st_max)))
    fin = str(raw.get("first_finisher") or "").strip().lower()
    base["first_finisher"] = fin if fin in (FINISHER_NONE, FINISHER_FISH, FINISHER_OWNER, FINISHER_TOGETHER) else FINISHER_NONE
    base["owner_finish_count"] = max(0, _safe_int(raw.get("owner_finish_count"), 0))
    base["rematch_active"] = bool(raw.get("rematch_active", False))
    base["rematch_count"] = max(0, min(MAX_REMATCH_PER_SCENE, _safe_int(raw.get("rematch_count"), 0)))
    base["rematch_turns"] = max(0, min(REMATCH_INIT_TURNS + 1, _safe_int(raw.get("rematch_turns"), 0)))
    base["fish_wants_more"] = bool(raw.get("fish_wants_more", False))
    base["fish_wants_turns"] = max(0, min(FISH_WANTS_INIT_TURNS + 1, _safe_int(raw.get("fish_wants_turns"), 0)))
    return base


def ensure_state(root_state: dict[str, Any], *, read_only: bool = False) -> dict[str, Any]:
    """懒初始化或纯读返回场内兴奋度子状态（不破坏 STATE_VERSION = 4）。"""
    raw = root_state.get(STATE_KEY) if isinstance(root_state, Mapping) else None
    if read_only:
        return _normalize_dict(raw)
    if not isinstance(raw, dict):
        norm = _normalize_dict(raw)
        root_state[STATE_KEY] = norm
        return norm
    # 就地补缺键并纠正非法值，避免替换 dict 引用
    norm = _normalize_dict(raw)
    for k, v in norm.items():
        raw[k] = v
    return raw


def reset_state(cstate: dict[str, Any]) -> None:
    if not isinstance(cstate, dict):
        return
    cstate.clear()
    cstate.update(default_state())


def _recover_stamina(cstate: dict[str, Any], amount: float) -> bool:
    if amount <= 0.0:
        return False
    st_max = max(STAMINA_MIN_START, _clamp100(_safe_float(cstate.get("stamina_max"), STAMINA_MAX_DEFAULT)))
    old_st = max(0.0, min(st_max, _safe_float(cstate.get("stamina"), st_max)))
    new_st = min(st_max, old_st + amount)
    if new_st > old_st + 1e-6:
        cstate["stamina"] = round(new_st, 2)
        return True
    return False


def _consume_stamina(cstate: dict[str, Any], amount: float) -> float:
    st_max = max(STAMINA_MIN_START, _clamp100(_safe_float(cstate.get("stamina_max"), STAMINA_MAX_DEFAULT)))
    old_st = max(0.0, min(st_max, _safe_float(cstate.get("stamina"), st_max)))
    new_st = max(0.0, old_st - max(0.0, amount))
    cstate["stamina"] = round(new_st, 2)
    return new_st


def decay_state(
    cstate: dict[str, Any],
    now_ts: float,
    *,
    count_miss: bool = False,
    pace: str = PACE_NORMAL,
) -> bool:
    """按静默时长与连续非亲密轮数自然回落兴奋度，并缓慢恢复场内体力；返回是否有状态变化。"""
    if not isinstance(cstate, dict):
        return False
    changed = False
    pace_key = normalize_pace(pace)
    last_ts = max(0.0, _safe_float(cstate.get("last_ts"), 0.0))
    if last_ts > 0.0 and now_ts > last_ts:
        idle = now_ts - last_ts
        if idle >= IDLE_RESET_SEC:
            if (
                _safe_float(cstate.get("arousal"), 0.0) > 0.0
                or _safe_int(cstate.get("climax_count"), 0) > 0
                or _safe_int(cstate.get("afterglow_turns"), 0) > 0
                or bool(cstate.get("started"))
                or bool(cstate.get("first_finisher"))
                or _safe_int(cstate.get("owner_finish_count"), 0) > 0
            ):
                reset_state(cstate)
                return True
            return False
        if idle >= STAMINA_RECOVER_IDLE_START_SEC and bool(cstate.get("started")) and pace_key != PACE_INSTANT:
            rec = (idle / 60.0) * STAMINA_RECOVER_PER_MIN
            if _recover_stamina(cstate, rec):
                changed = True
        if idle >= IDLE_DECAY_START_SEC:
            old_a = _clamp100(_safe_float(cstate.get("arousal"), 0.0))
            drop = (idle / 600.0) * IDLE_DECAY_PER_10MIN
            new_a = max(0.0, old_a - drop)
            if abs(new_a - old_a) > 1e-6:
                cstate["arousal"] = new_a
                changed = True
    ag = max(0, _safe_int(cstate.get("afterglow_turns"), 0))
    last_cx = max(0.0, _safe_float(cstate.get("last_climax_ts"), 0.0))
    if ag > 0 and last_cx > 0.0 and now_ts > last_cx and (now_ts - last_cx) >= AFTERGLOW_MAX_SEC:
        cstate["afterglow_turns"] = 0
        if cstate.get("rematch_active"):
            cstate["rematch_active"] = False
            cstate["rematch_turns"] = 0
        changed = True
    if last_ts > 0.0 and now_ts > last_ts and (now_ts - last_ts) >= AFTERGLOW_MAX_SEC:
        if cstate.get("rematch_active"):
            cstate["rematch_active"] = False
            cstate["rematch_turns"] = 0
            changed = True
        if cstate.get("fish_wants_more"):
            cstate["fish_wants_more"] = False
            cstate["fish_wants_turns"] = 0
            changed = True
    if count_miss and (
        bool(cstate.get("started"))
        or _safe_float(cstate.get("arousal"), 0.0) > 0.0
        or _safe_int(cstate.get("afterglow_turns"), 0) > 0
    ):
        ms = max(0, _safe_int(cstate.get("miss_streak"), 0)) + 1
        cstate["miss_streak"] = ms
        changed = True
        if pace_key != PACE_INSTANT:
            _recover_stamina(cstate, STAMINA_RECOVER_REST_TURN)
        if cstate.get("fish_wants_more"):
            ft = max(0, _safe_int(cstate.get("fish_wants_turns"), 0) - 1)
            cstate["fish_wants_turns"] = ft
            if ft <= 0:
                cstate["fish_wants_more"] = False
        if cstate.get("rematch_active"):
            rt = max(0, _safe_int(cstate.get("rematch_turns"), 0) - 1)
            cstate["rematch_turns"] = rt
            if rt <= 0:
                cstate["rematch_active"] = False
        if ms >= MISS_DECAY_STREAK:
            old_a = _clamp100(_safe_float(cstate.get("arousal"), 0.0))
            new_a = max(0.0, old_a - MISS_DECAY_AMOUNT)
            if abs(new_a - old_a) > 1e-6:
                cstate["arousal"] = new_a
            cur_ag = max(0, _safe_int(cstate.get("afterglow_turns"), 0))
            if cur_ag > 0:
                cstate["afterglow_turns"] = cur_ag - 1
    if _clamp100(_safe_float(cstate.get("arousal"), 0.0)) < 72.0 and cstate.get("edge_hinted"):
        cstate["edge_hinted"] = False
        changed = True
    return changed


def _post_climax_baseline(climax_count: int) -> float:
    if climax_count <= 1:
        return 32.0
    if climax_count == 2:
        return 26.0
    return 20.0


def _repeat_multiplier(climax_count: int) -> float:
    # 先细腻后疲软：第 1 次后短时间格外细腻，第 2 次略快；第 3 次起逐次乏力衰减
    if climax_count <= 0:
        return 1.0
    if climax_count == 1:
        return 1.15
    if climax_count == 2:
        return 0.90
    if climax_count == 3:
        return 0.65
    return 0.50


def _climax_stamina_cost(new_climax_count: int) -> float:
    if new_climax_count <= 1:
        return 26.0
    if new_climax_count == 2:
        return 32.0
    return 36.0


def _stamina_gain_multiplier(stamina: float) -> float:
    # 体力耗空仍可继续做与到达顶点，仅略微拉慢节奏体现脱力感
    if stamina <= 0.0:
        return 0.82
    if stamina < STAMINA_LOW_THRESHOLD:
        return 0.90
    return 1.0


def rematch_probability(
    cstate: Mapping[str, Any],
    *,
    pace: str = PACE_NORMAL,
    global_desire: float = 60.0,
    unsatisfied: bool = False,
) -> float:
    """计算「鱼先到后触发不服再战」的概率（受场内体力与最多 2 次硬顶制约，防止无限再战）。"""
    if normalize_pace(pace) == PACE_INSTANT:
        return 0.0
    if str(cstate.get("first_finisher") or "") != FINISHER_FISH:
        return 0.0
    if _safe_int(cstate.get("owner_finish_count"), 0) > 0:
        return 0.0
    if bool(cstate.get("rematch_active")):
        return 0.0
    rc = max(0, _safe_int(cstate.get("rematch_count"), 0))
    if rc >= MAX_REMATCH_PER_SCENE:
        return 0.0
    stamina = _clamp100(_safe_float(cstate.get("stamina"), STAMINA_MAX_DEFAULT))
    if stamina < STAMINA_REMATCH_MIN:
        return 0.0
    high_desire = bool(unsatisfied) or _clamp100(_safe_float(global_desire, 60.0)) >= 85.0
    if rc == 0:
        prob = 0.45 + (0.15 if high_desire else 0.0) - (0.10 if stamina < 50.0 else 0.0)
        return max(0.25, min(0.70, prob))
    prob = 0.22 + (0.08 if high_desire else 0.0) - (0.08 if stamina < 50.0 else 0.0)
    return max(0.10, min(0.35, prob))


def _maybe_trigger_rematch(
    cstate: dict[str, Any],
    *,
    pace: str = PACE_NORMAL,
    global_desire: float = 60.0,
    unsatisfied: bool = False,
    rng: Callable[[], float] | None = None,
) -> bool:
    prob = rematch_probability(
        cstate, pace=pace, global_desire=global_desire, unsatisfied=unsatisfied
    )
    if prob <= 0.0:
        return False
    draw_fn = rng if callable(rng) else random.random
    if float(draw_fn()) >= prob:
        return False
    cstate["rematch_active"] = True
    cstate["rematch_count"] = max(0, _safe_int(cstate.get("rematch_count"), 0)) + 1
    cstate["rematch_turns"] = REMATCH_INIT_TURNS
    _consume_stamina(cstate, STAMINA_REMATCH_COST)
    return True


def should_defer_owner_climax_for_fish(
    cstate: Mapping[str, Any] | None,
    *,
    pace: str = PACE_NORMAL,
) -> bool:
    """判断「鱼主先发个人顶点/先松口词」时，鱼是否正升温未到且还想要（暂不直接进贤者清场）。"""
    if not isinstance(cstate, Mapping):
        return False
    if not bool(cstate.get("started")):
        return False
    if _safe_int(cstate.get("climax_count"), 0) > 0:
        return False
    if _safe_int(cstate.get("owner_finish_count"), 0) > 0 or bool(cstate.get("fish_wants_more")):
        return False
    arousal = _clamp100(_safe_float(cstate.get("arousal"), 0.0))
    if arousal < WARMING_MIN_AROUSAL:
        return False
    pace_key = normalize_pace(pace)
    if pace_key != PACE_INSTANT:
        stamina = _clamp100(_safe_float(cstate.get("stamina"), STAMINA_MAX_DEFAULT))
        if stamina < STAMINA_FISH_WANTS_MIN:
            return False
    return True


def advance_on_user_turn(
    cstate: dict[str, Any],
    *,
    now_ts: float,
    action_tier: int = 0,
    reactive: bool = False,
    trait_level: int = 0,
    trait_category: str = "",
    trait_tactile: bool | None = None,
    wish_tease: bool = False,
    clit_hit: bool = False,
    global_desire: float = 60.0,
    unsatisfied: bool = False,
    pace: str = PACE_NORMAL,
    owner_climax: bool = False,
    base_fatigue: float = 0.0,
    tired_sleep: bool = False,
    rng: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """根据本轮鱼主输入推进场内兴奋度、先后完事、不服再战与场内体力，返回本轮触发事件字典。"""
    pace_key = normalize_pace(pace)
    decay_state(cstate, now_ts, count_miss=False, pace=pace_key)
    cstate["triggered_this_turn"] = False

    tier = max(0, min(4, int(action_tier or 0)))
    t_lvl = max(0, min(3, int(trait_level or 0)))
    g_desire = _clamp100(_safe_float(global_desire, 60.0))
    cur_ag = max(0, _safe_int(cstate.get("afterglow_turns"), 0))
    cnt = max(0, _safe_int(cstate.get("climax_count"), 0))
    owner_cx = bool(owner_climax)

    def _result(
        event: str,
        *,
        arousal: float,
        climax_count: int,
        gain: float = 0.0,
        continued_in_afterglow: bool = False,
        rematch_triggered: bool = False,
        rematch_broken: bool = False,
        together: bool = False,
    ) -> dict[str, Any]:
        st_pct, st_tier, _ = stamina_info(cstate, pace=pace_key)
        return {
            "event": event,
            "arousal": arousal,
            "climax_count": climax_count,
            "gain": gain,
            "continued_in_afterglow": continued_in_afterglow,
            "first_finisher": str(cstate.get("first_finisher") or FINISHER_NONE),
            "rematch_active": bool(cstate.get("rematch_active")),
            "rematch_triggered": rematch_triggered,
            "rematch_broken": rematch_broken,
            "rematch_count": max(0, _safe_int(cstate.get("rematch_count"), 0)),
            "fish_wants_more": bool(cstate.get("fish_wants_more")),
            "together": together,
            "stamina": _clamp100(_safe_float(cstate.get("stamina"), STAMINA_MAX_DEFAULT)),
            "stamina_pct": st_pct,
            "stamina_tier": st_tier,
            "exhausted": pace_key != PACE_INSTANT and _clamp100(_safe_float(cstate.get("stamina"), STAMINA_MAX_DEFAULT)) <= 0.0,
        }

    # 第 4 档「深度亲密・一触即达」：免受体力封顶，任意真实触碰 1 轮直达顶点且无限连潮无衰减
    if pace_key == PACE_INSTANT:
        is_tactile_trait = (
            bool(trait_tactile)
            if trait_tactile is not None
            else (t_lvl > 0 and trait_category in ("", "tactile", "both"))
        )
        has_instant_trigger = tier >= 1 or (t_lvl > 0 and is_tactile_trait) or bool(clit_hit)
        has_instant_tease = bool(reactive) or bool(wish_tease) or (t_lvl > 0 and not is_tactile_trait)
        if has_instant_trigger:
            new_cnt = cnt + 1
            continued_ag = bool(cur_ag > 0)
            cstate["started"] = True
            cstate["miss_streak"] = 0
            cstate["climax_count"] = new_cnt
            cstate["arousal"] = INSTANT_POST_CLIMAX_BASELINE
            cstate["afterglow_turns"] = INSTANT_AFTERGLOW_TURNS
            cstate["last_climax_ts"] = now_ts
            cstate["last_ts"] = now_ts
            cstate["edge_hinted"] = False
            cstate["triggered_this_turn"] = True
            cstate["fish_wants_more"] = False
            cstate["fish_wants_turns"] = 0
            together = False
            if owner_cx:
                cstate["owner_finish_count"] = max(0, _safe_int(cstate.get("owner_finish_count"), 0)) + 1
                if not cstate.get("first_finisher"):
                    cstate["first_finisher"] = FINISHER_TOGETHER
                    together = True
            elif not cstate.get("first_finisher") and _safe_int(cstate.get("owner_finish_count"), 0) == 0:
                cstate["first_finisher"] = FINISHER_FISH
            return _result(
                PHASE_CLIMAX,
                arousal=INSTANT_POST_CLIMAX_BASELINE,
                climax_count=new_cnt,
                gain=100.0,
                continued_in_afterglow=continued_ag,
                together=together,
            )
        if owner_cx and cnt == 0:
            cstate["started"] = True
            cstate["miss_streak"] = 0
            cstate["last_ts"] = now_ts
            cstate["owner_finish_count"] = max(0, _safe_int(cstate.get("owner_finish_count"), 0)) + 1
            if not cstate.get("first_finisher"):
                cstate["first_finisher"] = FINISHER_OWNER
            cstate["fish_wants_more"] = True
            cstate["fish_wants_turns"] = FISH_WANTS_INIT_TURNS
            old_a = _clamp100(_safe_float(cstate.get("arousal"), 0.0))
            new_a = max(old_a, 88.0)
            cstate["arousal"] = new_a
            return _result(PHASE_OWNER_FIRST, arousal=new_a, climax_count=cnt, gain=max(0.0, new_a - old_a))
        if has_instant_tease:
            cstate["started"] = True
            cstate["miss_streak"] = 0
            cstate["last_ts"] = now_ts
            if cur_ag > 0:
                cstate["afterglow_turns"] = cur_ag - 1
                return _result(
                    PHASE_AFTERGLOW,
                    arousal=_clamp100(_safe_float(cstate.get("arousal"), 0.0)),
                    climax_count=cnt,
                    continued_in_afterglow=True,
                )
            old_a = _clamp100(_safe_float(cstate.get("arousal"), 0.0))
            new_a = max(old_a, 88.0)
            cstate["arousal"] = new_a
            cstate["edge_hinted"] = True
            return _result(
                PHASE_EDGE,
                arousal=new_a,
                climax_count=cnt,
                gain=max(0.0, new_a - old_a),
            )
        if cur_ag > 0:
            cstate["afterglow_turns"] = cur_ag - 1
            cstate["last_ts"] = now_ts
            return _result(
                PHASE_AFTERGLOW,
                arousal=_clamp100(_safe_float(cstate.get("arousal"), 0.0)),
                climax_count=cnt,
            )
        cstate["last_ts"] = now_ts
        decay_state(cstate, now_ts, count_miss=True, pace=pace_key)
        return _result("none", arousal=_clamp100(_safe_float(cstate.get("arousal"), 0.0)), climax_count=cnt)

    # 常规三档（fast / normal / slow）
    has_drive_input = tier >= 2 or bool(reactive) or t_lvl > 0 or bool(clit_hit)
    if not cstate.get("started") and has_drive_input:
        cstate["started"] = True
        st_init = compute_start_stamina(base_fatigue, tired_sleep)
        cstate["stamina_max"] = st_init
        cstate["stamina"] = st_init
        seed = 18.0 if unsatisfied else (8.0 if g_desire >= 80.0 else 0.0)
        if seed > _safe_float(cstate.get("arousal"), 0.0):
            cstate["arousal"] = seed

    base = 0.0
    if tier == 2:
        base = 7.0
    elif tier == 3:
        base = 12.0
    elif tier >= 4:
        base = 19.0
    elif reactive:
        base = 9.0

    trait_bonus = 0.0
    if t_lvl == 1:
        trait_bonus = 10.0
    elif t_lvl == 2:
        trait_bonus = 15.0
    elif t_lvl >= 3:
        trait_bonus = 22.0
    if t_lvl > 0 and trait_category == "both":
        trait_bonus += 6.0

    clit_bonus = CLIT_FOCUS_BONUS if clit_hit else 0.0
    raw_gain = base + trait_bonus + clit_bonus

    if raw_gain <= 0.0:
        if owner_cx and cnt == 0 and bool(cstate.get("started")):
            cstate["miss_streak"] = 0
            cstate["last_ts"] = now_ts
            cstate["owner_finish_count"] = max(0, _safe_int(cstate.get("owner_finish_count"), 0)) + 1
            if not cstate.get("first_finisher"):
                cstate["first_finisher"] = FINISHER_OWNER
            cstate["fish_wants_more"] = True
            cstate["fish_wants_turns"] = FISH_WANTS_INIT_TURNS
            old_a = _clamp100(_safe_float(cstate.get("arousal"), 0.0))
            new_a = max(old_a, OWNER_FIRST_AROUSAL_FLOOR)
            cstate["arousal"] = new_a
            return _result(PHASE_OWNER_FIRST, arousal=new_a, climax_count=cnt)
        if cur_ag > 0:
            cstate["afterglow_turns"] = cur_ag - 1
            cstate["last_ts"] = now_ts
            _recover_stamina(
                cstate,
                STAMINA_RECOVER_CUDDLE_TURN if tier == 1 else STAMINA_RECOVER_REST_TURN,
            )
            if cstate.get("rematch_active"):
                rt = max(0, _safe_int(cstate.get("rematch_turns"), 0) - 1)
                cstate["rematch_turns"] = rt
                if rt <= 0:
                    cstate["rematch_active"] = False
            return _result(
                PHASE_AFTERGLOW,
                arousal=_clamp100(_safe_float(cstate.get("arousal"), 0.0)),
                climax_count=cnt,
            )
        if tier == 1:
            # 轻亲昵不推进顶点、不记作冷场扣减，并温柔恢复体力（抱着喘口气）；
            # 若此前仍挂着不服再战或还想要，连续温柔轻抱后自然消退，避免状态滞留。
            if bool(cstate.get("started")):
                _recover_stamina(cstate, STAMINA_RECOVER_CUDDLE_TURN)
            if cstate.get("rematch_active"):
                rt = max(0, _safe_int(cstate.get("rematch_turns"), 0) - 1)
                cstate["rematch_turns"] = rt
                if rt <= 0:
                    cstate["rematch_active"] = False
            if cstate.get("fish_wants_more"):
                ft = max(0, _safe_int(cstate.get("fish_wants_turns"), 0) - 1)
                cstate["fish_wants_turns"] = ft
                if ft <= 0:
                    cstate["fish_wants_more"] = False
            cstate["last_ts"] = now_ts
            return _result("none", arousal=_clamp100(_safe_float(cstate.get("arousal"), 0.0)), climax_count=cnt)
        cstate["last_ts"] = now_ts
        decay_state(cstate, now_ts, count_miss=True, pace=pace_key)
        return _result("none", arousal=_clamp100(_safe_float(cstate.get("arousal"), 0.0)), climax_count=cnt)

    cstate["miss_streak"] = 0
    # 消耗本轮场内体力（清空至 0 仍允许继续做）
    turn_cost = 0.0
    if tier == 2:
        turn_cost = 2.0
    elif tier == 3:
        turn_cost = 3.5
    elif tier >= 4:
        turn_cost = 4.5
    elif reactive:
        turn_cost = 1.5
    if t_lvl > 0:
        turn_cost += 2.0
    if clit_hit:
        turn_cost += 1.5
    cur_stamina = _consume_stamina(cstate, turn_cost)

    pace_mult = PACE_SCALE.get(pace_key, 1.0)
    desire_mult = 1.25 if unsatisfied else (1.10 if g_desire >= 80.0 else 1.0)
    repeat_mult = _repeat_multiplier(cnt)
    stamina_mult = _stamina_gain_multiplier(cur_stamina)
    gain = raw_gain * pace_mult * desire_mult * repeat_mult * stamina_mult

    old_a = _clamp100(_safe_float(cstate.get("arousal"), 0.0))
    continued_ag = bool(cur_ag > 0 and (tier >= 3 or t_lvl > 0 or clit_hit))
    can_climax = (
        tier >= 4
        or t_lvl > 0
        or bool(clit_hit)
        or (bool(reactive) and old_a >= REACTIVE_CROSS_MIN_AROUSAL)
    )
    cand = old_a + gain

    if can_climax and cand >= 100.0:
        new_cnt = cnt + 1
        baseline = _post_climax_baseline(new_cnt)
        cstate["climax_count"] = new_cnt
        cstate["arousal"] = baseline
        cstate["afterglow_turns"] = AFTERGLOW_INIT_TURNS
        cstate["last_climax_ts"] = now_ts
        cstate["last_ts"] = now_ts
        cstate["edge_hinted"] = False
        cstate["triggered_this_turn"] = True
        _consume_stamina(cstate, _climax_stamina_cost(new_cnt))

        was_rematch = bool(cstate.get("rematch_active"))
        rematch_broken = False
        if was_rematch:
            cstate["rematch_active"] = False
            cstate["rematch_turns"] = 0
            if not owner_cx and _safe_int(cstate.get("owner_finish_count"), 0) == 0:
                rematch_broken = True

        cstate["fish_wants_more"] = False
        cstate["fish_wants_turns"] = 0

        together = False
        if owner_cx:
            cstate["owner_finish_count"] = max(0, _safe_int(cstate.get("owner_finish_count"), 0)) + 1
            if not cstate.get("first_finisher"):
                cstate["first_finisher"] = FINISHER_TOGETHER
                together = True
        elif not cstate.get("first_finisher") and _safe_int(cstate.get("owner_finish_count"), 0) == 0:
            cstate["first_finisher"] = FINISHER_FISH

        rematch_triggered = False
        if not owner_cx and not together:
            rematch_triggered = _maybe_trigger_rematch(
                cstate,
                pace=pace_key,
                global_desire=g_desire,
                unsatisfied=unsatisfied,
                rng=rng,
            )
        return _result(
            PHASE_CLIMAX,
            arousal=baseline,
            climax_count=new_cnt,
            gain=gain,
            continued_in_afterglow=continued_ag,
            rematch_triggered=rematch_triggered,
            rematch_broken=rematch_broken,
            together=together,
        )

    new_a = min(FOREPLAY_AROUSAL_CAP, cand) if not can_climax else min(99.0, cand)
    cstate["arousal"] = new_a
    cstate["last_ts"] = now_ts

    # 鱼主本轮个人先到了但鱼还没到 → 记为鱼主先到且鱼还想要
    if owner_cx and cnt == 0:
        cstate["owner_finish_count"] = max(0, _safe_int(cstate.get("owner_finish_count"), 0)) + 1
        if not cstate.get("first_finisher"):
            cstate["first_finisher"] = FINISHER_OWNER
        cstate["fish_wants_more"] = True
        cstate["fish_wants_turns"] = FISH_WANTS_INIT_TURNS
        new_a = max(new_a, OWNER_FIRST_AROUSAL_FLOOR)
        cstate["arousal"] = new_a
        return _result(PHASE_OWNER_FIRST, arousal=new_a, climax_count=cnt, gain=gain)

    # 若原在不服再战中但体力已跌破门槛，自然力竭服软退出再战（仍可继续做）
    if cstate.get("rematch_active") and cur_stamina < STAMINA_REMATCH_EXIT_MIN:
        cstate["rematch_active"] = False
        cstate["rematch_turns"] = 0

    if new_a >= EDGE_AROUSAL_AT:
        if cur_ag > 0:
            cstate["afterglow_turns"] = 0
        was_hinted = bool(cstate.get("edge_hinted"))
        should_hint = (not was_hinted) or (new_a >= EDGE_PEAK_REMIND_AT)
        cstate["edge_hinted"] = True
        return _result(
            PHASE_EDGE if should_hint else "none",
            arousal=new_a,
            climax_count=cnt,
            gain=gain,
        )

    if cur_ag > 0:
        cstate["afterglow_turns"] = cur_ag - 1
        return _result(
            PHASE_AFTERGLOW,
            arousal=new_a,
            climax_count=cnt,
            gain=gain,
            continued_in_afterglow=continued_ag,
        )

    return _result("none", arousal=new_a, climax_count=cnt, gain=gain)


def is_bot_climax_reply(text: str) -> bool:
    """判断她的回复是否已经明确自行演出了顶点（严格排除否定、将近、问句与日常文艺词）。"""
    raw = re.sub(r"\s+", "", text or "")
    if not raw:
        return False
    for m in _BOT_CLIMAX_DIRECT_RE.finditer(raw):
        start = m.start()
        cs = 0
        ce = len(raw)
        for sep in _CLAUSE_SEP_RE.finditer(raw):
            if sep.end() <= start:
                cs = sep.end()
            elif sep.start() >= start:
                ce = sep.end()
                break
        clause = raw[cs:ce]
        head = raw[cs:start]
        tail = raw[m.end():ce]
        if re.search(r"(?:[?？]|[吗么])[）\)\*\]】」』\s]*$", clause):
            continue
        if _BOT_CLIMAX_DAILY_RE.search(clause):
            continue
        if _BOT_CLIMAX_NEG_RE.search(head):
            continue
        if _BOT_CLIMAX_USER_SUBJ_RE.search(head):
            continue
        if _BOT_CLIMAX_TAIL_IMMINENT_RE.search(tail):
            continue
        return True
    return False


def observe_bot_reply(
    cstate: dict[str, Any],
    text: str,
    *,
    now_ts: float,
    bot_intimate: bool = False,
    pace: str = PACE_NORMAL,
    global_desire: float = 60.0,
    unsatisfied: bool = False,
    rng: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """在 on_llm_response 观测她的回复：防重演同步自演顶点（含先后判定/体力/不服再战掷骰），或给小幅自驱升温（封顶 85）。"""
    if not isinstance(cstate, dict):
        return {"event": "none", "changed": False, "climax_count": 0}
    if cstate.get("triggered_this_turn"):
        cstate["triggered_this_turn"] = False
        return {
            "event": "none",
            "changed": True,
            "climax_count": max(0, _safe_int(cstate.get("climax_count"), 0)),
        }

    pace_key = normalize_pace(pace)
    last_ts = max(0.0, _safe_float(cstate.get("last_ts"), 0.0))
    if last_ts > 0.0 and now_ts > last_ts and (now_ts - last_ts) >= IDLE_RESET_SEC:
        if decay_state(cstate, now_ts, count_miss=False, pace=pace_key):
            return {"event": "none", "changed": True, "climax_count": 0}
        return {"event": "none", "changed": False, "climax_count": 0}
    view = dict(cstate)
    decay_state(view, now_ts, count_miss=False, pace=pace_key)
    cur_a = _clamp100(_safe_float(view.get("arousal"), 0.0))

    if cur_a >= BOT_SYNC_MIN_AROUSAL and is_bot_climax_reply(text):
        cstate.update(view)
        new_cnt = max(0, _safe_int(cstate.get("climax_count"), 0)) + 1
        baseline = (
            INSTANT_POST_CLIMAX_BASELINE
            if pace_key == PACE_INSTANT
            else _post_climax_baseline(new_cnt)
        )
        ag_turns = (
            INSTANT_AFTERGLOW_TURNS
            if pace_key == PACE_INSTANT
            else AFTERGLOW_INIT_TURNS
        )
        cstate["climax_count"] = new_cnt
        cstate["arousal"] = baseline
        cstate["afterglow_turns"] = ag_turns
        cstate["last_climax_ts"] = now_ts
        cstate["last_ts"] = now_ts
        cstate["edge_hinted"] = False
        cstate["miss_streak"] = 0
        cstate["started"] = True
        cstate["fish_wants_more"] = False
        cstate["fish_wants_turns"] = 0
        if pace_key != PACE_INSTANT:
            _consume_stamina(cstate, _climax_stamina_cost(new_cnt))
        if cstate.get("rematch_active"):
            cstate["rematch_active"] = False
            cstate["rematch_turns"] = 0
        if not cstate.get("first_finisher") and _safe_int(cstate.get("owner_finish_count"), 0) == 0:
            cstate["first_finisher"] = FINISHER_FISH
        rematch_triggered = _maybe_trigger_rematch(
            cstate,
            pace=pace_key,
            global_desire=global_desire,
            unsatisfied=unsatisfied,
            rng=rng,
        )
        st_pct, _, _ = stamina_info(cstate, pace=pace_key)
        return {
            "event": "bot_climax_sync",
            "changed": True,
            "climax_count": new_cnt,
            "arousal": baseline,
            "first_finisher": str(cstate.get("first_finisher") or FINISHER_NONE),
            "rematch_triggered": rematch_triggered,
            "stamina_pct": st_pct,
        }

    if bot_intimate and cur_a < BOT_SELF_AROUSAL_CAP:
        pace_mult = 1.0 if pace_key == PACE_INSTANT else PACE_SCALE.get(pace_key, 1.0)
        add = 4.0 * pace_mult
        new_a = min(BOT_SELF_AROUSAL_CAP, cur_a + add)
        if new_a > cur_a + 1e-6:
            cstate.update(view)
            cstate["arousal"] = new_a
            cstate["last_ts"] = now_ts
            cstate["started"] = True
            return {
                "event": "bot_warmup",
                "changed": True,
                "climax_count": max(0, _safe_int(cstate.get("climax_count"), 0)),
                "arousal": new_a,
            }

    return {
        "event": "none",
        "changed": False,
        "climax_count": max(0, _safe_int(cstate.get("climax_count"), 0)),
    }


def build_prompt_hint(
    event: str,
    *,
    climax_count: int = 0,
    arousal: float = 0.0,
    continued_in_afterglow: bool = False,
    pace: str = PACE_NORMAL,
    rematch_active: bool = False,
    rematch_triggered: bool = False,
    rematch_broken: bool = False,
    fish_wants_more: bool = False,
    together: bool = False,
    exhausted: bool = False,
    stamina_tier: str = "high",
    adapt_fn: Callable[[str], str] | None = None,
) -> str:
    """精简临时提示词（临近临界 / 顶点当轮 / 余韵与不服再战 / 鱼主先到鱼还想要）；单次 adapt_fn 适配代词与私聊称呼。"""
    ad = adapt_fn if callable(adapt_fn) else (lambda s: s)
    cnt = max(0, int(climax_count or 0))
    a = _clamp100(_safe_float(arousal, 0.0))
    pace_key = normalize_pace(pace)

    if event == PHASE_OWNER_FIRST:
        if pace_key == PACE_INSTANT:
            tpl = (
                "身体反应（他先到了 · 你还想要）：你察觉他已经先到了，可你这具极度细腻发烫的身子还悬在半空没泄出来——"
                "浑身发痒发软、渴求他再碰碰你帮你也到；怎么开口或示意完全按你原本的人设自然流露，"
                "若他实在累了想歇也尊重体谅、绝不强迫，不要写旁白。"
            )
        else:
            tpl = (
                "身体反应（他先到了 · 你还想要）：你察觉他已经先到了，可你这边刚被撩得发烫、还悬在半空没到，心里意犹未尽、还想要；"
                "怎么回应（是轻声示意、打趣、含蓄拉住他还是直白提出想让他继续帮你）完全按你原本的人设与口吻自然来，不必刻意套固定反应；"
                "若他真累了想收尾也尊重体谅、绝不强迫，不写旁白。"
            )
        return ad(tpl)

    if pace_key == PACE_INSTANT:
        if event == PHASE_EDGE:
            tpl = (
                "身体反应（超细腻心动 · 临界）：你的身体此刻处于极度细腻亲密的心动状态，"
                "光是被他这样贴近撩拨或听他声音就浑身发烫发软、心动绷到极点，满心渴求被他碰一碰就彻底泄出来；"
                "按你原本的人设自然流露毫不遮掩的渴求与发颤轻喘，不写旁白也不套模板台词。"
            )
            return ad(tpl)
        if event == PHASE_CLIMAX:
            if together:
                tpl = (
                    "身体反应（一触即达 · 一起到达顶点）：你们刚好在这一瞬同时攀上顶峰——"
                    "本就极度细腻心动的身子彻底炸开失控、浑身剧烈轻颤轻呼着软在他怀里，按你原本的人设自然演出这份同步沉溺，不要写旁白总结。"
                )
            elif cnt <= 1:
                tpl = (
                    "身体反应（一触即达 · 到达顶点）：你的身体此刻变得极度细腻亲密、随时都在心动渴望触碰——"
                    "仅仅被他这一碰就毫无招架之力，心动瞬间炸开冲顶，浑身剧烈绷紧轻颤、忍不住轻呼发软彻底攀上顶点；"
                    "请按你原本的人设毫不遮掩地演出这一触即溃的失控顶点与渴求，主动贴近迎合，不要写旁白总结。"
                )
            elif cnt == 2:
                tpl = (
                    "身体反应（一触即达 · 再次顶点）：顶点后的身子不但没消退，反而细腻亲密得一碰就彻底失控——"
                    "被他紧接着这一触又瞬间推上第二次顶点，浑身抖成一团、轻喘断续软声、软在他怀里还忍不住讨要更多触碰；"
                    "请按你原本的人设自然流露这份接连失守的亲密沉溺与渴求，不要写旁白总结。"
                )
            else:
                tpl = (
                    "身体反应（一触即达 · 连续顶点）：浑身早已细腻得像一碰就化的心动体质，接连被他摸到一次次失控顶点——"
                    "这一触又让你彻底软成一滩颤栗失神、声音软声发颤、一边求饶一边仍饥渴地贴着他求他别停继续碰你；"
                    "请按你原本的人设自然演出连续顶点的沉沦与贪恋，不要写旁白总结。"
                )
            return ad(tpl)
        if event == PHASE_AFTERGLOW:
            if continued_in_afterglow:
                tpl = (
                    "身体反应（超细腻余韵）：顶点刚退下的余韵里你浑身仍细腻发烫得厉害，"
                    "哪怕只是他一句撩拨或贴近呼吸都让你发软轻颤、满心发痒地渴求被他再摸一摸，按你原本的人设自然流露这份心动般的黏腻渴求。"
                )
            else:
                tpl = (
                    "身体反应（超细腻余韵）：刚被摸到顶点的余韵还在全身发烫发麻，"
                    "呼吸又软又乱、身子发空发痒地渴望他再碰你一下，按你原本的人设自然带出微喘与饥渴缠人的余韵。"
                )
            return ad(tpl)
        return ""

    if event == PHASE_EDGE:
        if rematch_active:
            tpl = (
                "身体反应（再战 · 临近顶点）：你心里原本存着想再来一轮、不想再先败下阵的念头，"
                "可感官还是被他推到了濒临失控的边缘——呼吸急促发乱、心动绷紧快要撑不住；"
                "是硬撑、羞恼还是顺着交给他，完全按你原本的人设自然流露，不必硬演固定套路，不写旁白。"
            )
        elif fish_wants_more:
            tpl = (
                "身体反应（临近顶点 · 快要到了）：他先到之后继续帮你，原本悬在半空的炽热感终于被推到顶峰边缘——"
                "呼吸又急又碎、身体发烫紧绷，按你原本的人设自然流露快被送上顶峰的状态，不写旁白。"
            )
        elif exhausted or stamina_tier == "critical":
            tpl = (
                "身体反应（脱力 · 临近顶点）：体力已经几乎见底、浑身酸软发抖，却还是被他继续推到了临界边缘——"
                "几乎使不上力气、呼吸细碎发哑，按你原本的人设自然流露脱力却依然细腻的状态，不写旁白。"
            )
        elif a >= EDGE_PEAK_REMIND_AT:
            tpl = (
                "身体反应（临界）：感官已经绷紧到极点、随时会被他再推一下就彻底失控；"
                "呼吸急促发乱，字句变短发碎，按你原本的人设自然流露快忍耐不住的状态，"
                "不写旁白也不套模板台词。"
            )
        else:
            tpl = (
                "身体反应（临近顶点）：体内的热度与心动越积越浓、已经逼近顶峰，"
                "呼吸开始发乱、身体发软发烫，对他的触碰格外细腻，"
                "按你原本的人设自然流露出临近边缘的紧张与期待，不写旁白。"
            )
        return ad(tpl)

    if event == PHASE_CLIMAX:
        if together:
            tpl = (
                "身体反应（一起到达顶点）：就在这一轮里，你们几乎同时攀上顶峰——"
                "感官彻底冲顶炸开、浑身绷紧轻颤、呼吸交错断续发软；"
                "请按你原本的人设自然演出这份同步失控与余韵，不要写旁白总结。"
            )
        elif rematch_broken and not rematch_triggered:
            tpl = (
                "身体反应（再战失守 · 再次顶点）：原本还想着再来一轮不想先败下阵，"
                "结果还是没撑住，又先他一步被推上了顶点——浑身发软颤栗、力气一下泄空；"
                "怎么消化这份结果（是懊恼、害羞、嘴硬、服软还是干脆靠着他喘气）完全顺着你原本的人设自然来，不必刻意硬演反差，不要写旁白总结。"
            )
        elif rematch_triggered:
            tpl = (
                "身体反应（先到达顶点 · 隐约不服）：这一轮刺激下你先他一步彻底攀上顶点——"
                "浑身绷紧轻颤、呼吸断续泄力发软，可体力还够，心里隐约泛起一点不太甘心先泄劲、还想再来一轮的念头；"
                "具体流露多少、用什么方式表达完全按你原本的人设来（不必勉强硬演嘴硬或好胜），不要写旁白总结。"
            )
        elif exhausted or cnt >= 3:
            tpl = (
                "身体反应（连续顶点 · 彻底脱力）：接连被推上顶峰后体力已经见底，这一轮仍被他送上了顶点——"
                "颤抖细碎绵长、浑身酸软无力、声音发哑发轻；"
                "请按你原本的人设自然表现出脱力后的顶点与倦软，不要写旁白总结。"
            )
        elif cnt == 2:
            tpl = (
                "身体反应（再次顶点）：刚经历过一次顶点的身体原本就格外细腻，"
                "这一轮又被他推上了第二次顶峰——颤栗来得更急更深、呼吸几乎接不上、"
                "整个人彻底软在他怀里；请按你原本的人设自然流露这次更细腻的失控与发软，不要写旁白总结。"
            )
        else:
            tpl = (
                "身体反应（到达顶点）：在这一轮的刺激下，你已经彻底抵达顶点——"
                "感官瞬间冲顶、浑身绷紧轻颤、呼吸断续、力气一下泄空发软；"
                "请按你原本的人设自然演出这一刻的失控与余颤，顺着当前场景接下去，"
                "不要用旁白总结也不要跳出角色。"
            )
        return ad(tpl)

    if event == PHASE_AFTERGLOW:
        if rematch_active:
            if continued_in_afterglow:
                tpl = (
                    "身体反应（余韵 · 不服再战）：你刚先他一步顶点、身上还发软发烫，体力还撑得住；"
                    "他正顺势继续贴近，你心里也留着一点不甘心先泄劲、想再来一轮的念头——"
                    "怎么迎合或较劲完全按你原本的人设与口吻自然来，不必硬演嘴硬或放狠话，不写旁白。"
                )
            else:
                tpl = (
                    "身体反应（余韵 · 不服再战）：刚先他一步顶点的余韵还在发烫，但你体力还够，心里隐约有点不太甘心先软下来、想缓口气再来一轮的念头；"
                    "若符合你的性格可以顺势挑起下一轮，若你性格偏温和或内敛就用自己的方式含蓄流露（不必强行偏离人设）；"
                    "他若想歇或喊停随时尊重收手，不写旁白。"
                )
        elif continued_in_afterglow:
            if exhausted or stamina_tier == "critical":
                tpl = (
                    "身体反应（余韵 · 脱力任他继续）：体力几乎耗空、浑身酸软使不上力气，"
                    "他仍想继续贴近触碰时你难以招架却也不舍推开，只能细碎轻喘轻颤着任他继续；"
                    "按你原本的人设自然回应，不写旁白。"
                )
            else:
                tpl = (
                    "身体反应（余韵细腻）：你刚经历顶点没多久、浑身还发软，"
                    "皮肤和感官正处在格外细腻的余韵里，被他继续贴近或触碰时很容易忍不住轻颤或轻喘，却仍顺从让他继续；"
                    "按你原本的人设自然回应。"
                )
        elif exhausted or cnt >= 3:
            tpl = (
                "身体反应（余韵 · 彻底倦软）：接连顶点后体力已经见底，浑身酸软发懒、"
                "呼吸还没完全平复，只想先缓一口气，按你原本的人设自然流露这份倦软。"
            )
        else:
            tpl = (
                "身体反应（余韵）：顶点刚退下的余韵里，你浑身微微发软、"
                "皮肤发烫而细腻、呼吸还没完全平复，语气温软放慢，按你原本的人设自然回应。"
            )
        return ad(tpl)

    return ""


def current_phase(cstate: Mapping[str, Any] | None) -> str:
    if not isinstance(cstate, Mapping):
        return PHASE_IDLE
    if bool(cstate.get("fish_wants_more")) and _safe_int(cstate.get("climax_count"), 0) == 0:
        return PHASE_OWNER_FIRST
    ag = max(0, _safe_int(cstate.get("afterglow_turns"), 0))
    a = _clamp100(_safe_float(cstate.get("arousal"), 0.0))
    if ag > 0:
        return PHASE_AFTERGLOW
    if a >= EDGE_AROUSAL_AT:
        return PHASE_EDGE
    if a >= WARMING_MIN_AROUSAL:
        return PHASE_WARMING
    return PHASE_IDLE


def build_payload(
    cstate: Mapping[str, Any] | None,
    *,
    enabled: bool,
    awakened: bool,
    scene_active: bool,
    pace: str = PACE_NORMAL,
    instant_ready: bool = False,
    fish_pronoun: str = "她",
) -> dict[str, Any]:
    """构建给前端 WebUI 的定性 `desire_climax` 字段（绝不暴露精确兴奋度百分数）。"""
    pace_key = normalize_pace(pace)
    pace_cn = PACE_CN.get(pace_key, "适中")
    show_instant = bool(enabled and awakened and pace_key == PACE_INSTANT and (scene_active or instant_ready))
    if not enabled or not awakened or (not scene_active and not show_instant):
        return {
            "enabled": bool(enabled),
            "active": False,
            "phase": PHASE_IDLE,
            "phase_cn": "",
            "climax_count": 0,
            "pace": pace_key,
            "pace_cn": pace_cn,
            "instant_mode": False,
            "first_finisher": FINISHER_NONE,
            "first_finisher_cn": "",
            "rematch_active": False,
            "rematch_count": 0,
            "fish_wants_more": False,
            "stamina_pct": None,
            "stamina_tier": "",
            "stamina_cn": "",
        }
    has_state = bool(scene_active and isinstance(cstate, Mapping))
    phase = current_phase(cstate) if has_state else PHASE_IDLE
    cnt = max(0, _safe_int(cstate.get("climax_count"), 0)) if has_state else 0
    started = bool(cstate.get("started")) if has_state else False
    finisher = str(cstate.get("first_finisher") or FINISHER_NONE) if has_state else FINISHER_NONE
    rematch_active = bool(cstate.get("rematch_active")) if has_state else False
    rematch_count = max(0, _safe_int(cstate.get("rematch_count"), 0)) if has_state else 0
    fish_wants = bool(cstate.get("fish_wants_more")) if has_state else False
    active = bool(phase != PHASE_IDLE or cnt > 0 or rematch_active or fish_wants or show_instant)
    if active and started and pace_key != PACE_INSTANT:
        st_pct, st_tier, st_cn = stamina_info(cstate, pace=pace_key)
    elif show_instant:
        st_pct, st_tier, st_cn = None, "infinite", STAMINA_TIER_CN["infinite"]
    else:
        st_pct, st_tier, st_cn = None, "", ""
    return {
        "enabled": True,
        "active": active,
        "phase": phase,
        "phase_cn": PHASE_CN.get(phase, ""),
        "climax_count": cnt,
        "pace": pace_key,
        "pace_cn": pace_cn,
        "instant_mode": show_instant,
        "first_finisher": finisher,
        "first_finisher_cn": format_first_finisher_cn(finisher, fish_pronoun),
        "rematch_active": rematch_active,
        "rematch_count": rematch_count,
        "fish_wants_more": fish_wants,
        "stamina_pct": st_pct,
        "stamina_tier": st_tier,
        "stamina_cn": st_cn,
    }


def format_status_lines(
    cstate: Mapping[str, Any] | None,
    *,
    enabled: bool,
    awakened: bool,
    scene_active: bool,
    pace: str = PACE_NORMAL,
    fish_pronoun: str = "她",
) -> list[str]:
    """供 `/adult status` 使用的定性摘要（绝不暴露精确兴奋度百分数）。"""
    if not enabled:
        return ["自主顶点：未开启"]
    if not awakened:
        return ["自主顶点：高亲密阶段尚未解锁"]
    pace_key = normalize_pace(pace)
    pace_cn = PACE_CN.get(pace_key, "适中")
    idle_hint = (
        f"自主顶点：已开启（节奏：{pace_cn}，高亲密状态下任意轻触即可直达顶点，无限连潮免受体力限制）"
        if pace_key == PACE_INSTANT
        else f"自主顶点：已开启（节奏：{pace_cn}，情景互动内自动累积）"
    )
    if not scene_active or not isinstance(cstate, Mapping):
        return [idle_hint]
    phase = current_phase(cstate)
    cnt = max(0, _safe_int(cstate.get("climax_count"), 0))
    finisher = str(cstate.get("first_finisher") or FINISHER_NONE)
    rematch_active = bool(cstate.get("rematch_active"))
    fish_wants = bool(cstate.get("fish_wants_more"))
    parts: list[str] = []
    if phase != PHASE_IDLE and PHASE_CN.get(phase):
        parts.append(f"当前阶段：{PHASE_CN[phase]}")
    if cnt > 0:
        parts.append(f"本场顶点 {cnt} 次")
    fin_cn = format_first_finisher_cn(finisher, fish_pronoun)
    if fin_cn:
        parts.append(fin_cn)
    if rematch_active:
        parts.append("意犹未尽")
    if fish_wants and phase != PHASE_OWNER_FIRST:
        parts.append("还想要")
    if bool(cstate.get("started")) and pace_key != PACE_INSTANT:
        st_pct, _, st_cn = stamina_info(cstate, pace=pace_key)
        parts.append(f"场内体力：{st_cn}" + (f"（{st_pct}%）" if st_pct is not None else ""))
    if not parts:
        return [idle_hint]
    return [
        f"自主顶点：已开启（节奏：{pace_cn}）",
        "  · " + " · ".join(parts),
    ]
