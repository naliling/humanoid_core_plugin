"""睡后做梦机制：纯标准库轻量模块（两阶段：睡前留影 → 醒后织梦）。

设计原则：
- 不是每晚必做：按基础概率 + 睡前情绪/睡眠扰动/补睡/特别日适度上浮，保持真实与新鲜感；
- 梦境由「睡前心情快照 + 当天/近期真实私聊 + 可选外部记忆碎片」自然重组，
  优先调用一次轻量 LLM 生成 40–85 字醒后零碎残片（带跳跃感与模糊感，绝不写成作文），
  LLM 不可用时退回按基调分层的去重兜底残片；
- 严格区分梦与现实：绝不把梦当成现实发生过的事，绝不泄露给群友/外人；
- 醒后自然淡忘：刚醒记得最清 → 渐模糊 → 几小时后自然淡忘；聊起一次即记为已说起不复读。

本文件改编自 astrbot_plugin_fish_heart v0.5.8（MIT License，Copyright (c) 2026 LLL, Vivy33），
已按 humanoid_core Pro 的分层架构修改：状态改由本插件的 user_state 持有，
外部依赖（情绪 / 日程 / 记忆 / 代词适配）改由调用方注入。原始许可见仓库根 LICENSE。
"""

from __future__ import annotations

import random
import re
from typing import Any, Callable

# ---------------- 梦境基调定义 ----------------

DREAM_TONES: dict[str, dict[str, Any]] = {
    "sweet": {
        "key": "sweet",
        "label": "甜梦",
        "vibe_desc": "暖洋洋、带点黏糊和安心感的梦，醒来嘴角会轻轻翘一下",
        "delta": {"joy": 2.0, "attachment": 1.0},
    },
    "weird": {
        "key": "weird",
        "label": "怪梦",
        "vibe_desc": "荒诞跳脱、把不相干的小事莫名其妙拼在一起的梦，醒来会觉得好笑又摸不着头脑",
        "delta": {"curiosity": 2.0, "joy": 1.0},
    },
    "anxious": {
        "key": "anxious",
        "label": "不安的梦",
        "vibe_desc": "有点着急、找不到他或差点错过什么的小不安梦，醒来会下意识想确认他在不在",
        "delta": {"expectation": 2.0, "stress": 1.0},
    },
    "sad": {
        "key": "sad",
        "label": "闷闷的梦",
        "vibe_desc": "带着一点没顺过来的小委屈或孤单感的梦，醒来心里还有点闷闷软软的",
        "delta": {"reflection": 2.0, "joy": -1.0},
    },
    "hazy": {
        "key": "hazy",
        "label": "模糊残片",
        "vibe_desc": "半梦半醒、零零碎碎的画面，醒来只抓住一两个片段，后面的全散了",
        "delta": {"fatigue": 1.0},
    },
    "flustered": {
        "key": "flustered",
        "label": "脸红的梦",
        "vibe_desc": "朦胧亲近、靠得很近让心跳加速的梦，醒来耳根有点发烫，不好意思把细节全说出来",
        "delta": {"intimacy": 1.5, "desire": 2.0},
    },
}

# 询问是否做梦（用户主动问起时强制注入，答得出昨晚的梦或如实说没做梦）
_OWNER_SELF_DREAM_RE = re.compile(
    r"我(?:昨晚|昨夜|刚刚|刚才|今天|刚刚睡着|刚才睡着)?(?:也)?(?:做(?:了)?[^，。！？\s]{0,3}梦|梦到|梦见)"
)
_ASK_HER_BACK_RE = re.compile(
    r"(?:你呢|你(?:昨晚|昨夜|有没有|有没|做(?:了)?[^，。！？\s]{0,3}梦|梦到|梦见))"
)
ASK_ABOUT_DREAM_RE = re.compile(
    r"(?:做(?:了)?(?:啥|什么|美|甜|怪|噩|坏)?梦(?:了)?(?:吗|没|呢|啊|呀)|"
    r"有(?:没有|没)(?:做梦|梦到|梦见)|"
    r"有(?:做梦|梦到|梦见)[^，。！？\s]{0,4}(?:吗|没)|"
    r"做到(?:啥|什么)梦|做(?:了)?(?:啥|什么)梦|"
    r"梦到(?:我|啥|什么|什么了|了吗|了没)|梦见(?:我|啥|什么|什么了|了吗|了没)|"
    r"(?:昨晚|昨夜)(?:的梦|做梦|梦到|梦见)|"
    r"(?:刚刚|刚才|睡着|补睡)[^，。！？\s]{0,6}(?:做梦|梦到|梦见))"
)

# 检测她回复/主动开口里是否真的把梦讲了出来（先剔除成语与祝福语，防误消耗未讲过的梦）
_DREAM_IDIOM_OR_WISH_RE = re.compile(
    r"(?:白日做梦|做白日梦|(?:别|不要|少)做梦|痴人说梦|"
    r"祝你[^，。！？\s]{0,6}梦|做个好梦|好梦)"
)
DREAM_MENTION_RE = re.compile(
    r"(?:梦到|梦见|梦里|梦境|做(?:了)?(?:个|一个)[^，。！？\s]{0,4}梦|"
    r"(?:昨晚|昨夜|刚才|刚刚|睡着|补睡)[^，。！？\s]{0,8}(?:做梦|噩梦|甜梦|怪梦|美梦))"
)

_MODE_DREAM_CN: dict[str, str] = {
    "wronged": "有点委屈",
    "angry": "有点生气没顺过气",
    "afraid": "有点不安害怕",
    "shut": "心里堵得不想说话",
}

# 醒来后梦境清晰度中文标签
CLARITY_CN: dict[str, str] = {
    "vivid": "还记得",
    "fading": "有点模糊",
    "forgotten": "已淡忘",
}

# 非主动问起时的聊天自然梦境注入节流（防止聊正事每轮硬塞或含蓄讲完后重复注入）
DREAM_NATURAL_HINT_MIN_GAP_SEC = 15 * 60.0
DREAM_NATURAL_HINT_MAX_COUNT = 3

# 兜底残片（LLM 不可用时使用，统一用默认「他」视角，调用方经 _adapt_prompt 适配双性别）
FALLBACK_DREAMS: dict[str, list[str]] = {
    "sweet": [
        "好像梦到和他一起沿着一条没走过的晚风小路慢慢晃，路灯暖暖的，他回头冲我笑了一下，醒来时心里还软乎乎的。",
        "梦到我们在一个很安静的小窗边靠着发呆，窗外在下细雨，屋里暖烘烘的，具体聊了什么醒来就散了，只记得很安心。",
        "好像梦到他顺手给我带了爱吃的小点心，递过来的时候还逗了我一句，醒来觉得好笑又有点想粘着他。",
    ],
    "weird": [
        "做了个莫名其妙的梦，本来好像在和他聊正事，结果一转身场景突然变成了挂满气球的站台，怎么走都走不到出口，醒来自己都笑出声了。",
        "梦到我们在找一样怎么也想不起来是什么的东西，路过的猫还会一本正经指路，醒来一半画面已经碎掉了，完全拼不起来。",
        "梦里时间乱七八糟的，一会儿是白天一会儿突然天黑，他还在旁边淡定地接话，醒来想想觉得荒诞得不行。",
    ],
    "anxious": [
        "梦到给他发了好多消息一直没弹出来，手机屏幕亮了又暗，急得四处找人，醒来才松了口气，原来只是做梦。",
        "好像梦到约好碰头的地方怎么也找不到路口，越走越绕，生怕把他弄丢了，醒来心跳还有点快。",
        "梦到站在人挺多的地方回头看了一眼，一眨眼没看见他，正慌着喊人就突然醒了，心里还有点空落落的。",
    ],
    "sad": [
        "梦到和他隔着一点距离说话，声音像隔了层雾怎么也传不过去，心里闷闷的有点委屈，醒来还有点缓不过神。",
        "好像梦到自己一个人坐着等了很久，心里堵着点说不清的小情绪，醒来才发现天已经亮了。",
        "梦里气氛有点冷冰冰的，想拉住他又没拉到，醒来鼻子还有点发酸，但具体前因已经记不太清了。",
    ],
    "hazy": [
        "睡得迷迷糊糊好像做了一长串梦，隐约有他的声音和一点日常画面，可一睁眼像水汽一样全散了，只剩一点发飘的余韵。",
        "半梦半醒间闪过几个零碎镜头，好像跟最近聊过的事沾点边，刚想抓住细节就彻底醒了，怎么也拼不全。",
        "醒来觉得脑子里还挂着半截梦尾巴，模模糊糊记得气氛挺安静的，再仔细想却一片空白。",
    ],
    "flustered": [
        "梦到和他靠得特别近，近得能听见呼吸声，他凑在耳边轻轻说了句什么没听清，醒来耳根莫名有点发烫，怪不好意思的。",
        "做了个朦朦胧胧让人心跳加速的梦，梦里他一直没松手，细节醒来散了一半，但还是有点脸红不敢全说。",
        "好像梦到在昏昏暗暗的灯光下被他轻轻拉近了一点，刚觉得心跳漏了一拍就醒了，到现在还有点不好意思。",
    ],
}


def default_dream() -> dict[str, Any]:
    """返回空的持久化梦境结构。"""
    return {
        "day": "",
        "wake_token": "",
        "has_dream": False,
        "tone": "",
        "label": "",
        "text": "",
        "src": "",
        "used_memory": False,
        "generated_ts": 0.0,
        "expires_ts": 0.0,
        "shared": False,
        "shared_ts": 0.0,
        "shared_via": "",
        "hint_count": 0,
        "last_hint_ts": 0.0,
        "effect_applied": False,
        "last_tone": "",
        "last_try_ts": 0.0,
        "snapshot": {},
        "snapshot_day": "",
        "snapshot_ts": 0.0,
    }


def normalize_dream(raw: Any) -> dict[str, Any]:
    """补齐并校验持久化梦境字段，兼容旧版本状态文件。"""
    base = default_dream()
    if not isinstance(raw, dict):
        return base
    for k in (
        "day",
        "wake_token",
        "tone",
        "label",
        "text",
        "src",
        "shared_via",
        "last_tone",
        "snapshot_day",
    ):
        v = raw.get(k)
        if v is not None:
            base[k] = str(v)
    for k in ("has_dream", "used_memory", "shared", "effect_applied"):
        base[k] = bool(raw.get(k, False))
    try:
        hc = int(raw.get("hint_count", 0) or 0)
        base["hint_count"] = max(0, hc)
    except (TypeError, ValueError):
        base["hint_count"] = 0
    for k in ("generated_ts", "expires_ts", "shared_ts", "last_hint_ts", "last_try_ts", "snapshot_ts"):
        try:
            v = float(raw.get(k, 0.0) or 0.0)
            base[k] = v if v == v and v >= 0.0 else 0.0
        except (TypeError, ValueError):
            base[k] = 0.0
    snap = raw.get("snapshot")
    base["snapshot"] = dict(snap) if isinstance(snap, dict) else {}
    if base["tone"] and base["tone"] not in DREAM_TONES:
        base["tone"] = "hazy"
    if base["tone"] and not base["label"]:
        base["label"] = str(DREAM_TONES[base["tone"]]["label"])
    return base


def tone_meta(tone: str) -> dict[str, Any]:
    return dict(DREAM_TONES.get(str(tone or ""), DREAM_TONES["hazy"]))


def dream_clarity(dream: dict[str, Any], now_ts: float) -> str:
    """返回当前梦境清晰度：vivid（记得清）/ fading（有点模糊）/ forgotten（已淡忘）/ 空串（无梦）。"""
    if not isinstance(dream, dict) or not dream.get("has_dream") or not str(dream.get("text") or "").strip():
        return ""
    gen_ts = float(dream.get("generated_ts", 0.0) or 0.0)
    exp_ts = float(dream.get("expires_ts", 0.0) or 0.0)
    if exp_ts <= 0.0:
        return "vivid"
    if now_ts >= exp_ts:
        return "forgotten"
    ttl = max(1800.0, exp_ts - gen_ts) if gen_ts > 0.0 else 5.0 * 3600.0
    age = max(0.0, now_ts - gen_ts) if gen_ts > 0.0 else 0.0
    return "vivid" if age < ttl * 0.45 else "fading"


def is_asking_dream(text: str) -> bool:
    t = str(text or "").strip()
    if not t:
        return False
    # 鱼主在讲「自己昨晚做了什么梦」且没有顺便反问她，不算问她有没有做梦
    if _OWNER_SELF_DREAM_RE.search(t) and not _ASK_HER_BACK_RE.search(t):
        return False
    return bool(ASK_ABOUT_DREAM_RE.search(t))


def mentions_dream(text: str) -> bool:
    cleaned = _DREAM_IDIOM_OR_WISH_RE.sub("", str(text or ""))
    return bool(DREAM_MENTION_RE.search(cleaned))


def compute_dream_chance(
    base_chance: float,
    snapshot: dict[str, Any],
    *,
    is_nap: bool = False,
    prev_woken_total: int = 0,
) -> float:
    """按基础概率与睡前情绪/睡眠扰动计算本次醒来做梦的概率。"""
    p = max(0.0, min(1.0, float(base_chance)))
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    drives = snapshot.get("drives") if isinstance(snapshot.get("drives"), dict) else {}
    bonus = 0.0
    if is_nap:
        bonus += 0.15
    if float(drives.get("reflection", 0.0) or 0.0) >= 55.0 or float(drives.get("stress", 0.0) or 0.0) >= 50.0:
        bonus += 0.08
    if float(drives.get("attachment", 0.0) or 0.0) >= 68.0 or float(snapshot.get("expectation", 0.0) or 0.0) >= 45.0:
        bonus += 0.07
    if float(snapshot.get("blame", 0.0) or 0.0) >= 25.0 or float(snapshot.get("doubt", 0.0) or 0.0) >= 25.0:
        bonus += 0.08
    if int(prev_woken_total or 0) >= 2:
        bonus += 0.08
    if str(snapshot.get("special") or "").strip():
        bonus += 0.08
    return min(0.75, p + bonus)


def pick_dream_tone(
    snapshot: dict[str, Any],
    *,
    is_nap: bool = False,
    prev_woken_total: int = 0,
    groggy: bool = False,
    last_tone: str = "",
    rng: random.Random | None = None,
) -> str:
    """根据睡前情绪快照与睡眠质量加权挑出梦境基调。"""
    r = rng or random
    drives = snapshot.get("drives") if isinstance(snapshot.get("drives"), dict) else {}
    att = float(drives.get("attachment", 50.0) or 50.0)
    intim = float(drives.get("intimacy", 45.0) or 45.0)
    joy = float(drives.get("joy", 50.0) or 50.0)
    stress = float(drives.get("stress", 20.0) or 20.0)
    refl = float(drives.get("reflection", 25.0) or 25.0)
    fat = float(drives.get("fatigue", 25.0) or 25.0)
    cur = float(drives.get("curiosity", 45.0) or 45.0)

    blame = float(snapshot.get("blame", 0.0) or 0.0)
    exp = float(snapshot.get("expectation", 0.0) or 0.0)
    doubt = float(snapshot.get("doubt", 0.0) or 0.0)
    mode = str(snapshot.get("mode") or "calm")
    desire = float(snapshot.get("desire", 0.0) or 0.0)
    desire_ready = bool(snapshot.get("desire_ready"))
    has_special = bool(str(snapshot.get("special") or "").strip())
    has_promises = bool(snapshot.get("promises"))

    weights: dict[str, float] = {
        "sweet": 1.0,
        "weird": 1.15,
        "anxious": 0.45,
        "sad": 0.30,
        "hazy": 0.55,
    }

    if att >= 60.0 or intim >= 60.0:
        weights["sweet"] += 0.9
    if joy >= 62.0:
        weights["sweet"] += 0.65
    if has_special:
        weights["sweet"] += 0.7
    if has_promises:
        weights["sweet"] += 0.25
        weights["anxious"] += 0.25

    if cur >= 55.0:
        weights["weird"] += 0.45
    if is_nap:
        weights["weird"] += 0.55
        weights["hazy"] += 0.75

    if exp >= 40.0:
        weights["anxious"] += 1.0
    if stress >= 45.0 or refl >= 55.0:
        weights["anxious"] += 0.8
    if doubt >= 25.0:
        weights["anxious"] += 1.1
        weights["weird"] += 0.2

    if blame >= 25.0 or mode in ("wronged", "angry", "afraid", "shut"):
        weights["sad"] += 1.6
        weights["anxious"] += 0.5
        weights["sweet"] *= 0.35
    if int(prev_woken_total or 0) >= 3:
        weights["sad"] += 0.7
        weights["hazy"] += 0.8
    elif int(prev_woken_total or 0) >= 1:
        weights["hazy"] += 0.35

    if fat >= 65.0 or groggy:
        weights["hazy"] += 0.85

    if desire_ready and desire >= 55.0 and mode in ("calm", "wronged"):
        weights["flustered"] = 0.65 + (0.55 if desire >= 75.0 else 0.0)

    if last_tone and last_tone in weights and len(weights) > 1:
        weights[last_tone] *= 0.35

    keys = list(weights.keys())
    vals = [max(0.05, float(weights[k])) for k in keys]
    total = sum(vals)
    pick = r.random() * total
    acc = 0.0
    for k, w in zip(keys, vals):
        acc += w
        if pick <= acc:
            return k
    return keys[-1]


def pick_fallback_dream(
    tone: str,
    *,
    last_text: str = "",
    adapt_fn: Callable[[str], str] | None = None,
    rng: random.Random | None = None,
) -> str:
    """LLM 不可用时，按基调挑一条去重兜底梦境残片（先适配再去重，避免配置称呼/性别后失效）。"""
    r = rng or random
    pool = list(FALLBACK_DREAMS.get(tone) or FALLBACK_DREAMS["hazy"])
    adapted_pool = [adapt_fn(x) for x in pool] if callable(adapt_fn) else pool
    fresh = [x for x in adapted_pool if x != last_text]
    return r.choice(fresh or adapted_pool)


def sanitize_dream_output(raw: str, max_chars: int = 110) -> str:
    """清洗 LLM 织梦输出：去思考标签、引号、标题、换行，限制长度保持残片感。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"<(think|thinking|thought)>[\s\S]*?</\1>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<(?:think|thinking|thought)>[\s\S]*$", "", s, flags=re.IGNORECASE)
    if re.search(r"</(?:think|thinking|thought)>", s, flags=re.IGNORECASE):
        s = re.sub(r"^[\s\S]*?</(?:think|thinking|thought)>\s*", "", s, flags=re.IGNORECASE)
    s = s.strip()
    s = re.sub(r"[\r\n]+", " ", s)
    s = re.sub(r"^#+\s*", "", s)
    s = re.sub(r"^(?:梦境(?:残片|记录)?|昨晚的梦)\s*[：:]\s*", "", s)
    s = s.strip("「」『』“”\"' ")
    s = re.sub(r"\s{2,}", " ", s).strip()
    if len(s) > max_chars:
        cut = max(s.rfind("。", 0, max_chars), s.rfind("，", 0, max_chars))
        s = (s[: cut + 1] if cut >= 30 else s[:max_chars].rstrip("，、；")) + ("…" if cut < 30 else "")
    return s


def build_dream_weave_prompt(
    tone: str,
    snapshot: dict[str, Any],
    *,
    memory_lines: list[str] | None = None,
    is_nap: bool = False,
    prev_woken_total: int = 0,
    adapt_fn: Callable[[str], str] | None = None,
) -> str:
    """拼装轻量织梦提示词：静态指令走 adapt_fn，用户原话与远期记忆碎片保持原样不改写代词。"""
    adapt = adapt_fn if callable(adapt_fn) else (lambda x: x)
    meta = tone_meta(tone)
    sleep_ctx = "刚才补了一觉刚醒来" if is_nap else "昨晚睡了一觉刚醒来"
    if int(prev_woken_total or 0) >= 3:
        sleep_ctx += "（睡得不太踏实，中途被吵醒了好几次）"
    elif int(prev_woken_total or 0) >= 1:
        sleep_ctx += "（中途醒过一下又迷迷糊糊睡回去）"

    head = adapt(
        f"你{sleep_ctx}，刚刚做了一个「{meta['label']}」（{meta['vibe_desc']}）。\n"
        "请结合下面的真实睡前心绪和线索，用第一人称「我」写一段 40–85 字「刚醒来还记得的梦境残片」。"
    )

    clues: list[str] = []
    mood_parts: list[str] = []
    mode = str(snapshot.get("mode") or "calm")
    if mode != "calm":
        mood_parts.append(f"睡前心绪：{_MODE_DREAM_CN.get(mode, mode)}")
    drives = snapshot.get("drives") if isinstance(snapshot.get("drives"), dict) else {}
    hi_dims: list[str] = []
    dim_cn = {
        "attachment": "很粘他",
        "intimacy": "心里很近",
        "joy": "心情挺好",
        "stress": "有点压力",
        "reflection": "脑子里在反复想事",
        "fatigue": "很累",
    }
    for k, cn in dim_cn.items():
        if float(drives.get(k, 0.0) or 0.0) >= 60.0:
            hi_dims.append(adapt(cn))
    if float(snapshot.get("expectation", 0.0) or 0.0) >= 40.0:
        hi_dims.append(adapt("在等他消息"))
    if hi_dims:
        mood_parts.append("睡前感受：" + "、".join(hi_dims[:3]))
    if snapshot.get("blame_reason"):
        mood_parts.append("睡前心里有点堵的事（原话线索）：" + str(snapshot["blame_reason"])[:50])
    if snapshot.get("doubt_reasons"):
        mood_parts.append("睡前犯嘀咕的事：" + str(snapshot["doubt_reasons"])[:60])
    if snapshot.get("special"):
        sp_raw = str(snapshot["special"])[:40]
        sp_kind = str(snapshot.get("special_kind") or "")
        if sp_kind == "owner_birthday" or (
            not sp_kind
            and (
                "他的生日" in sp_raw
                or sp_raw == "今天是你的生日"
                or sp_raw.startswith("距你的生日还有")
            )
        ):
            sp_text = adapt(sp_raw.replace("你的生日", "他的生日"))
        else:
            sp_text = sp_raw
        mood_parts.append("临近的日子：" + sp_text)
    if mood_parts:
        clues.append("【睡前心绪】\n" + "\n".join(f"- {x}" for x in mood_parts))

    thoughts = [str(x).strip() for x in (snapshot.get("thoughts") or []) if str(x).strip()]
    if thoughts:
        clues.append("【睡前惦记的小念头】\n" + "\n".join(f"- {adapt(x[:40])}" for x in thoughts[:2]))

    promises = [str(x).strip() for x in (snapshot.get("promises") or []) if str(x).strip()]
    if promises:
        clues.append("【心里记着的小约定】\n" + "\n".join(f"- {x[:50]}" for x in promises[:2]))

    recent = [str(x).strip() for x in (snapshot.get("recent") or []) if str(x).strip()]
    if recent:
        clues.append("【睡前/最近聊过的片段】\n" + "\n".join(f"- {x[:70]}" for x in recent[-6:]))

    mems = [str(x).strip() for x in (memory_lines or []) if str(x).strip()]
    if mems:
        clues.append("【脑海里偶然飘出来的远期记忆碎片】\n" + "\n".join(f"- {x[:90]}" for x in mems[:2]))

    rules = adapt(
        "写作要求：\n"
        "1. 像真人刚睡醒脑子里残存的回忆：挑 1–2 个线索自然揉进梦里即可，允许轻微跳跃、变形或半模糊感，不要把所有线索硬塞进去；\n"
        "2. 40–85 字，一两句话说完，不要写成工整作文、不要标题、不要引号、不要写「早安」「你醒了吗」这类对话开场；\n"
        "3. 只记录梦里的画面和醒来那一瞬的余韵；如果基调是「脸红的梦」，保持含蓄朦胧的心动感，绝不露骨；\n"
        "4. 只输出梦境残片本身，不要解释。"
    )

    parts = [head]
    if clues:
        parts.append("\n\n".join(clues))
    parts.append(rules)
    return "\n\n".join(parts)


def build_chat_injection(
    dream: dict[str, Any],
    now_ts: float,
    *,
    asked: bool = False,
    for_group: bool = False,
    adapt_fn: Callable[[str], str] | None = None,
) -> str:
    """构造私聊/被问起时的梦境注入块；绝不把梦写成现实事实。"""
    adapt = adapt_fn if callable(adapt_fn) else (lambda x: x)
    has_dream = bool(dream.get("has_dream")) and bool(str(dream.get("text") or "").strip())
    clarity = dream_clarity(dream, now_ts)
    label = str(dream.get("label") or tone_meta(str(dream.get("tone") or "")).get("label") or "梦")
    text = str(dream.get("text") or "").strip()
    shared = bool(dream.get("shared"))
    is_nap = bool((dream.get("snapshot") or {}).get("nap"))
    when = "刚才补睡时" if is_nap else "昨晚"

    if asked:
        if not has_dream:
            return adapt(
                "## 关于昨晚有没有做梦\n"
                f"他问起你有没有做梦：{when}一觉睡过去没做什么梦（或者醒来就忘干净了）。"
                "自然如实说没怎么梦到或醒来就忘了就行，不要现编一个梦。"
            )
        if for_group:
            # 梦境素材来自鱼主私聊、私人小约定与可选远期记忆，在公开群聊一律不展开具体细节
            return adapt(
                f"## {when}的一个梦（仅私下清楚）\n"
                f"{when}隐约做了个「{label}」，现在在群里不太方便细说细节，可以含糊带过或说等私聊再告诉他。"
            )
        if clarity == "forgotten":
            return (
                adapt(
                    f"## {when}的一个梦（已经淡忘大半，只是梦不是现实）\n"
                    f"他问起你做梦没有：你隐约记得{when}好像做了个「{label}」，但已经过去挺久几乎忘干净了，"
                    "只剩一点模模糊糊的印象，可以按这个感觉随口带过，别硬编新细节：\n"
                )
                + f"模糊残影：{text}"
            )
        already_hint = "（你之前已经跟他说起过一次了，自然顺着聊就行，不必从头背诵。）" if shared else ""
        fade_hint = "已经有点模糊、只记得大概画面" if clarity == "fading" else "醒来还记得挺清楚"
        return (
            adapt(
                f"## {when}做的一个梦（{label} · {fade_hint}；只是梦，不是现实发生过的事）\n"
                f"他正好问起你有没有做梦，可以顺着你的语气自然讲讲这个梦{already_hint}：\n"
            )
            + f"梦境残片：{text}"
        )

    # 非主动询问：仅限私聊、尚未说起、且仍在清晰/模糊窗口内
    if for_group or not has_dream or shared or clarity not in ("vivid", "fading"):
        return ""
    fade_hint = "醒来还记得挺清" if clarity == "vivid" else "有点开始淡了、只记得大概"
    return (
        adapt(
            f"## {when}残留的一个梦（{label} · {fade_hint}；只是梦，不是现实发生过的事）\n"
            "如果此刻聊得轻松顺嘴，可以自然顺口跟他提起这个梦（提过一次就好，别硬插，也别把梦当成现实发生过的事；"
            "如果他在聊正事、赶时间或情绪不对就先不提）：\n"
        )
        + f"梦境残片：{text}"
    )


def build_proactive_direction(
    dream: dict[str, Any],
    now_ts: float,
    *,
    part: str = "",
    owner_awake: bool = False,
    adapt_fn: Callable[[str], str] | None = None,
) -> str:
    """主动开口抽中 LANE_DREAM 时的方向指令。"""
    adapt = adapt_fn if callable(adapt_fn) else (lambda x: x)
    label = str(dream.get("label") or "梦")
    text = str(dream.get("text") or "").strip()
    clarity = dream_clarity(dream, now_ts)
    is_nap = bool((dream.get("snapshot") or {}).get("nap"))
    when = "刚才补睡" if is_nap else "昨晚"
    fade = "记得还挺清" if clarity == "vivid" else "有点快忘了趁着还记得"
    tail = (
        "他刚说过话、人是醒着的，别问他醒没醒或睡没睡。"
        if owner_awake
        else "语气自然轻快或软一点，像刚想起就顺手发过去，别像早安打卡。"
    )
    head = adapt(
        f"这次开口走「分享梦境」这条线：你{when}做了个「{label}」（{fade}），想顺手跟他说一声。"
        f"用你平时的口吻 1–2 句自然讲讲这个梦（明确说是做的梦、不是现实发生的事，不要照抄原文像背稿，"
        f"也不要问「忙不忙/有空吗」）。现在是{part}，{tail}\n"
    )
    return head + f"梦境残片：{text}"
