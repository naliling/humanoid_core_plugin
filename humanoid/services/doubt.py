"""怀疑与戒心模块：纯本地 0-token 轻量状态模块。

统一承载三种基于客观行为反差触发的怀疑风味，不增加九维负担、不打乱既有责怪档：
  - catch（有点怀疑 / 不太买账 → 不太相信）：晚安后群里冒泡、敷衍哄、连夸敷衍、小约定推脱或过期
  - insecure（有点多心 → 胡思乱想）：私聊等回话期间在群里连聊、高依恋遇长沉默
  - guarded（有点戒心 → 心存戒备）：刚哄好不久又被凶、心结未消再遇敷衍、群友惹生气后的短期定向防备

设计原则：
  1. 只由可证明的客观信号触发，绝不凭关键词臆测“对方在撒谎”；
  2. 语气放开给角色人设发挥（允许轻酸、拆台、带小刺或追问说法），仅守三条底线：
     围绕真实起因不编造、不骂人威胁、对方认真解释/兑现后愿意给台阶松口；
  3. 在生气/害怕/回避档自动退隐不打架；高怀疑（>=55）时暂收隐藏欲与成人层，
     自然衰减或解开后自动恢复。

本文件改编自 astrbot_plugin_fish_heart v0.5.8（MIT License，Copyright (c) 2026 LLL, Vivy33），
已按 humanoid_core Pro 的分层架构修改：状态改由本插件的 user_state 持有，
外部依赖（情绪 / 日程 / 记忆 / 代词适配）改由调用方注入。原始许可见仓库根 LICENSE。
"""

from __future__ import annotations

import time
from typing import Any

KIND_CATCH = "catch"          # 有点怀疑 / 拆台
KIND_INSECURE = "insecure"    # 有点多心 / 吃小醋
KIND_GUARDED = "guarded"      # 有点戒心 / 吵后防备
VALID_KINDS = (KIND_CATCH, KIND_INSECURE, KIND_GUARDED)

DOUBT_MILD_AT = 25.0          # 轻度犯嘀咕门槛（进心情标签 & 注入）
DOUBT_HIGH_AT = 55.0          # 较重怀疑门槛（暂收隐藏欲/成人层 & 主动聚焦）
DOUBT_LOG_CAP = 4
# 起因保留时长要明显长于数值淡去时间：数值归零时日志会一并清空，
# 太短的话长心跳间隔/离线补跳后会出现「还有怀疑值却没有起因、风味退回 catch」。
DOUBT_LOG_KEEP_HOURS = 48.0
DOUBT_DECAY_RATE = 0.08       # 每心跳自然回落 8%（约 6h 掉半，12h 明显淡去）

# 客观行为反差窗口
GOODNIGHT_CATCH_MIN_SEC = 5 * 60.0     # 私聊道晚安 5 分钟后在群里冒泡才算抓包
GOODNIGHT_CATCH_MAX_SEC = 4 * 3600.0   # 超过 4 小时不算同一晚的晚安抓包
DM_IGNORE_MIN_SEC = 30 * 60.0          # 主动私聊等满 30 分钟未回
DM_IGNORE_GROUP_MIN_MSGS = 2           # 期间在群里至少连聊 2 句才算“晾私聊聊群”
WHIPLASH_WINDOW_SEC = 12 * 3600.0      # 刚哄好回日常 12 小时内又挨凶 → 反复横跳戒心
MEMBER_GUARD_HOURS = 24.0              # 群友惹生气消气后，对其个人的定向戒心时长
MEMBER_GUARD_CAP = 8

KIND_MOOD_CN: dict[str, str] = {
    KIND_CATCH: "有点怀疑",
    KIND_INSECURE: "有点多心",
    KIND_GUARDED: "有点戒心",
}

KIND_MOOD_HIGH_CN: dict[str, str] = {
    KIND_CATCH: "不太相信",
    KIND_INSECURE: "胡思乱想",
    KIND_GUARDED: "心存戒备",
}

# 特定铁证型起因的专属轻度心情词（如晚安抓包已抓现行，不写“有点怀疑/半信半疑”）
CODE_MOOD_CN: dict[str, str] = {
    "goodnight_group": "不太买账",
}

# 「最近的变化」里的短事件名（面板那一列很窄，原句放不下；完整起因看虚线框）
CODE_EVENT_CN: dict[str, str] = {
    "goodnight_group": "晚安抓包",
    "dm_ignore_group": "晾私聊聊群",
    "fake_comfort": "敷衍打发",
    "mind_knot_fake": "旧账又敷衍",
    "praise_bored": "连夸敷衍",
    "promise_expired": "约定过期",
    "promise_deferred": "约定推脱",
    "silent_6h": "久等没回",
    "silent_24h": "一天没回",
    "whiplash": "吵后反复",
}


def event_label(code: str, why: str = "") -> str:
    c = str(code or "").strip()
    w = str(why or "").strip()
    if c == "goodnight_group" and "说要去睡" in w:
        return "说睡抓包"
    if c in CODE_EVENT_CN:
        return CODE_EVENT_CN[c]
    return f"犯嘀咕（{w[:8]}）" if w else "犯嘀咕"


KIND_BRIEF: dict[str, str] = {
    KIND_CATCH: "心里有点怀疑，有点犯嘀咕",
    KIND_INSECURE: "心里有点打鼓，泛着点小醋",
    KIND_GUARDED: "心里还留着点戒心，没那么容易信",
}

# 兜底主动台词（LLM 不可用时使用，均不编造具体近况）
FALLBACK_PROACTIVE: dict[str, tuple[str, ...]] = {
    KIND_CATCH: (
        "总觉得你刚才那话有点敷衍，真的假的呀",
        "问你个事，你之前说的还算数吗",
        "刚才那件事，我其实还有点不太信",
    ),
    KIND_INSECURE: (
        "你这会儿是不是没那么想理我呀",
        "等半天不见你回，心里有点没底",
        "是不是我有点烦人了，怎么半天不理我",
    ),
    KIND_GUARDED: (
        "前头那件事我其实还没完全信过去，你认真跟我说说",
        "嘴上说没事，但我心里还是有点打鼓",
        "你这次说的是认真的吗",
    ),
}


def default_meta() -> dict[str, Any]:
    return {
        "last_goodnight_ts": 0.0,
        "last_goodnight_style": "",
        "goodnight_caught_ts": 0.0,
        "dm_ignore_group_count": 0,
        "dm_ignore_caught_ts": 0.0,
        "last_calm_recover_ts": 0.0,
        # 最近一次主动开口是不是发在私聊（群友模式主动发群时为 False，不算「私聊等回话」）
        "proactive_dm": True,
        # 晚安抓包单次私聊主动拆台（0.5.0）：抓到后短延迟去私聊戳一句，零新增配置
        "sleep_catch_dm_due_ts": 0.0,
        "sleep_catch_dm_expires_ts": 0.0,
        "sleep_catch_dm_catch_ts": 0.0,
        "sleep_catch_dm_last_ts": 0.0,
        "sleep_catch_dm_last_text": "",
        "sleep_catch_dm_text": "",
        "sleep_catch_dm_style": "",
        "cooldowns": {},
    }


def normalize_meta(raw: Any) -> dict[str, Any]:
    base = default_meta()
    if not isinstance(raw, dict):
        return base
    for k in (
        "last_goodnight_ts",
        "goodnight_caught_ts",
        "dm_ignore_caught_ts",
        "last_calm_recover_ts",
        "sleep_catch_dm_due_ts",
        "sleep_catch_dm_expires_ts",
        "sleep_catch_dm_catch_ts",
        "sleep_catch_dm_last_ts",
    ):
        try:
            base[k] = float(raw.get(k, 0.0) or 0.0)
        except (TypeError, ValueError):
            base[k] = 0.0
    try:
        base["dm_ignore_group_count"] = max(0, int(raw.get("dm_ignore_group_count", 0) or 0))
    except (TypeError, ValueError):
        base["dm_ignore_group_count"] = 0
    base["proactive_dm"] = bool(raw.get("proactive_dm", True))
    base["sleep_catch_dm_last_text"] = str(raw.get("sleep_catch_dm_last_text") or "").strip()[:120]
    base["sleep_catch_dm_text"] = str(raw.get("sleep_catch_dm_text") or "").strip()[:80]
    for sk in ("last_goodnight_style", "sleep_catch_dm_style"):
        sv = str(raw.get(sk) or "").strip()
        base[sk] = sv if sv in ("goodnight", "sleep") else ""
    cds = raw.get("cooldowns")
    if isinstance(cds, dict):
        clean_cd: dict[str, float] = {}
        for ck, cv in cds.items():
            try:
                fv = float(cv)
                if fv > 0:
                    clean_cd[str(ck)[:40]] = fv
            except (TypeError, ValueError):
                continue
        base["cooldowns"] = clean_cd
    return base


def clamp_doubt(v: Any) -> float:
    try:
        val = float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if val != val:  # NaN
        return 0.0
    return max(0.0, min(100.0, val))


def doubt_level(value: Any) -> int:
    v = clamp_doubt(value)
    if v >= DOUBT_HIGH_AT:
        return 2
    if v >= DOUBT_MILD_AT:
        return 1
    return 0


def is_doubt_suppressed(mode: str) -> bool:
    """生气 / 害怕 / 回避档由主冲突接管，怀疑层退隐不打架。"""
    return str(mode or "calm") not in ("calm", "wronged")


def prune_doubt_log(
    rows: list[Any] | None, *, now_ts: float | None = None
) -> list[dict[str, Any]]:
    now = float(now_ts if now_ts is not None else time.time())
    keep_sec = DOUBT_LOG_KEEP_HOURS * 3600.0
    out: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            ts = float(row.get("ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts <= 0 or now - ts > keep_sec:
            continue
        kind = str(row.get("kind") or KIND_CATCH)
        if kind not in VALID_KINDS:
            kind = KIND_CATCH
        why = str(row.get("why") or "").strip()[:48]
        if not why:
            continue
        try:
            delta = round(float(row.get("d", 0.0) or 0.0), 1)
        except (TypeError, ValueError):
            delta = 0.0
        out.append(
            {
                "ts": ts,
                "kind": kind,
                "code": str(row.get("code") or "")[:32],
                "d": delta,
                "why": why,
                "private": bool(row.get("private", False)),
            }
        )
    out.sort(key=lambda r: float(r["ts"]))
    return out[-DOUBT_LOG_CAP:]


def dominant_kind(
    rows: list[Any] | None, *, now_ts: float | None = None
) -> str:
    clean = prune_doubt_log(rows, now_ts=now_ts)
    if not clean:
        return KIND_CATCH
    return str(clean[-1].get("kind") or KIND_CATCH)


def dominant_code(
    rows: list[Any] | None, *, now_ts: float | None = None
) -> str:
    clean = prune_doubt_log(rows, now_ts=now_ts)
    if not clean:
        return ""
    return str(clean[-1].get("code") or "")


def mood_cn_for_kind(kind: str, level: int = 1, code: str = "") -> str:
    k = kind if kind in VALID_KINDS else KIND_CATCH
    if int(level or 0) >= 2:
        return KIND_MOOD_HIGH_CN.get(k, "不太相信")
    c = str(code or "").strip()
    if c and c in CODE_MOOD_CN:
        return CODE_MOOD_CN[c]
    return KIND_MOOD_CN.get(k, "有点怀疑")


def mood_for_doubt(
    value: Any,
    rows: list[Any] | None,
    *,
    mode: str = "calm",
    now_ts: float | None = None,
) -> str:
    if is_doubt_suppressed(mode):
        return ""
    level = doubt_level(value)
    if level <= 0:
        return ""
    kind = dominant_kind(rows, now_ts=now_ts)
    code = dominant_code(rows, now_ts=now_ts)
    return mood_cn_for_kind(kind, level, code=code)


def decay_doubt(value: Any, n: int = 1) -> float:
    cur = clamp_doubt(value)
    if cur <= 0.0:
        return 0.0
    steps = max(1, int(n or 1))
    nxt = cur * ((1.0 - DOUBT_DECAY_RATE) ** steps)
    return 0.0 if nxt < 1.0 else round(nxt, 2)


def add_doubt(
    cur_value: Any,
    log: list[Any] | None,
    meta: dict[str, Any] | None,
    *,
    delta: float,
    kind: str,
    code: str,
    why: str,
    now_ts: float | None = None,
    private: bool = False,
    cooldown_sec: float = 0.0,
    cooldown_key: str = "",
) -> tuple[float, list[dict[str, Any]], bool]:
    """累加怀疑值并记一条客观起因；命中冷却时不重复叠加。"""
    now = float(now_ts if now_ts is not None else time.time())
    cur = clamp_doubt(cur_value)
    clean_log = prune_doubt_log(log, now_ts=now)
    inc = float(delta or 0.0)
    if inc <= 0.0:
        return cur, clean_log, False

    m = meta if isinstance(meta, dict) else {}
    cds = m.get("cooldowns")
    if not isinstance(cds, dict):
        cds = {}
        m["cooldowns"] = cds
    # 清理超过 24 小时的旧冷却键，防止状态膨胀
    for ck in list(cds.keys()):
        try:
            if now - float(cds[ck]) > 24 * 3600.0:
                cds.pop(ck, None)
        except (TypeError, ValueError):
            cds.pop(ck, None)

    cd_k = str(cooldown_key or code or "").strip()[:40]
    if cooldown_sec > 0 and cd_k:
        last_ts = float(cds.get(cd_k, 0.0) or 0.0)
        if last_ts > 0 and now - last_ts < cooldown_sec:
            return cur, clean_log, False
        cds[cd_k] = now

    k = kind if kind in VALID_KINDS else KIND_CATCH
    reason = str(why or "").strip()[:48]
    nxt = round(clamp_doubt(cur + inc), 2)
    if reason:
        clean_log.append(
            {
                "ts": now,
                "kind": k,
                "code": str(code or "")[:32],
                "d": round(inc, 1),
                "why": reason,
                "private": bool(private),
            }
        )
        clean_log = clean_log[-DOUBT_LOG_CAP:]
    return nxt, clean_log, True


def relieve_doubt(
    cur_value: Any,
    log: list[Any] | None,
    *,
    amount: float,
    now_ts: float | None = None,
    drop_codes: tuple[str, ...] = (),
) -> tuple[float, list[dict[str, Any]], float]:
    """按真诚解释 / 道歉 / 哄 / 兑现约定等正向动作消解怀疑值。"""
    now = float(now_ts if now_ts is not None else time.time())
    cur = clamp_doubt(cur_value)
    clean_log = prune_doubt_log(log, now_ts=now)
    dec = max(0.0, float(amount or 0.0))
    if cur <= 0.0 or dec <= 0.0:
        return cur, clean_log, 0.0
    nxt = cur - dec
    if nxt < 1.0:
        return 0.0, [], round(cur, 2)
    nxt = round(nxt, 2)
    if drop_codes:
        drop_set = set(drop_codes)
        kept = [r for r in clean_log if str(r.get("code") or "") not in drop_set]
        # 只有还剩别的起因时才剔除；全是被解开的那类、数值又没归零时保留原起因，
        # 避免出现「还有怀疑值却说不出来由、风味退回 catch」。
        if kept:
            clean_log = kept
    return nxt, clean_log, round(cur - nxt, 2)


def has_active_code(
    rows: list[Any] | None,
    code: str,
    *,
    now_ts: float | None = None,
    max_age_hours: float = 6.0,
) -> bool:
    now = float(now_ts if now_ts is not None else time.time())
    max_sec = max(0.0, float(max_age_hours)) * 3600.0
    for row in prune_doubt_log(rows, now_ts=now):
        if str(row.get("code") or "") == code and now - float(row["ts"]) <= max_sec:
            return True
    return False


def latest_code_row(
    rows: list[Any] | None,
    code: str,
    *,
    now_ts: float | None = None,
    max_age_hours: float = DOUBT_LOG_KEEP_HOURS,
) -> dict[str, Any] | None:
    """返回指定 code 最近一条未过期的怀疑起因，无则返回 None。"""
    now = float(now_ts if now_ts is not None else time.time())
    max_sec = max(0.0, float(max_age_hours)) * 3600.0
    for row in reversed(prune_doubt_log(rows, now_ts=now)):
        if str(row.get("code") or "") == code and now - float(row["ts"]) <= max_sec:
            return row
    return None


def prune_guarded_members(
    book: Any, *, now_ts: float | None = None
) -> dict[str, dict[str, Any]]:
    now = float(now_ts if now_ts is not None else time.time())
    if not isinstance(book, dict):
        return {}
    items: list[tuple[str, dict[str, Any]]] = []
    for k, v in book.items():
        if not isinstance(v, dict):
            continue
        key = str(k or "").strip()
        if not key or key == "owner":
            continue
        try:
            until = float(v.get("until", 0.0) or 0.0)
            ts = float(v.get("ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if until <= now:
            continue
        items.append(
            (
                key,
                {
                    "label": str(v.get("label") or "这个人").strip()[:20] or "这个人",
                    "ts": ts or now,
                    "until": until,
                    "why": str(v.get("why") or "之前刚把你惹生气过").strip()[:40],
                },
            )
        )
    items.sort(key=lambda pair: float(pair[1]["ts"]))
    return dict(items[-MEMBER_GUARD_CAP:])


def note_guarded_member(
    book: Any,
    key: str,
    label: str,
    *,
    now_ts: float | None = None,
    hours: float = MEMBER_GUARD_HOURS,
) -> dict[str, dict[str, Any]]:
    now = float(now_ts if now_ts is not None else time.time())
    clean = prune_guarded_members(book, now_ts=now)
    k = str(key or "").strip()
    if not k or k == "owner":
        return clean
    clean[k] = {
        "label": str(label or "这个人").strip()[:20] or "这个人",
        "ts": now,
        "until": now + max(1.0, float(hours)) * 3600.0,
        "why": "之前刚把你惹生气过，还没完全放防备",
    }
    return prune_guarded_members(clean, now_ts=now)


def clear_guarded_member(
    book: Any, key: str, *, now_ts: float | None = None
) -> tuple[dict[str, dict[str, Any]], bool]:
    clean = prune_guarded_members(book, now_ts=now_ts)
    k = str(key or "").strip()
    if not k or k not in clean:
        return clean, False
    clean.pop(k, None)
    return clean, True


def format_reasons(
    rows: list[Any] | None,
    *,
    now_ts: float | None = None,
    is_group: bool = False,
    limit: int = 2,
) -> str:
    """提炼最近 1–2 条起因；群聊场景自动脱敏私聊小约定原文，防隐私外溢。"""
    clean = prune_doubt_log(rows, now_ts=now_ts)
    if not clean:
        return ""
    picked: list[str] = []
    seen: set[str] = set()
    for row in reversed(clean):
        why = str(row.get("why") or "").strip()
        if not why:
            continue
        if is_group and bool(row.get("private")):
            code = str(row.get("code") or "")
            if code in ("promise_expired", "promise_deferred"):
                why = "之前答应的事一直没下文"
            else:
                continue
        if why in seen:
            continue
        seen.add(why)
        picked.append(why)
        if len(picked) >= max(1, int(limit)):
            break
    return "；".join(picked)


def build_doubt_injection(
    value: Any,
    log: list[Any] | None,
    *,
    mode: str = "calm",
    is_group: bool = False,
    now_ts: float | None = None,
    adapt_fn: Any = None,
) -> tuple[int, str, str, str]:
    """生成注入给模型的怀疑提示行。

    返回 `(level, kind, sig, line)`；被压制或未达门槛时返回 `(0, "", "", "")`。
    `adapt_fn` 仅作用于文案模板，不篡改起因里引用的用户原文。
    """
    if is_doubt_suppressed(mode):
        return 0, "", "", ""
    level = doubt_level(value)
    if level <= 0:
        return 0, "", "", ""
    kind = dominant_kind(log, now_ts=now_ts)
    code = dominant_code(log, now_ts=now_ts)
    reasons = format_reasons(log, now_ts=now_ts, is_group=is_group, limit=2)
    cause_part = f"（起因：{reasons}）" if reasons else ""
    sig = f"{level}:{kind}:{code}:{reasons[:16]}"
    ad = adapt_fn if callable(adapt_fn) else (lambda s: s)

    if kind == KIND_CATCH:
        if code == "goodnight_group":
            if level >= 2:
                head = ad("已经抓到他言行不一、现在很不太信他的说辞")
                tail = ad(
                    "别轻易被一句甜话糊弄过去，可以顺着你的脾气带点小刺、轻酸、拆台或直接追问他是不是根本没睡；"
                    "只围绕真实起因，别编造没发生过的事、别骂人或威胁，他认真解释清楚了就愿意给台阶软下来。"
                )
            else:
                head = ad("已经抓到他言行不一，对这套说辞不太买账")
                tail = ad(
                    "可以顺着你的脾气轻酸、拆台或直接戳穿问他是不是根本没睡；"
                    "只围绕真实起因，别编造没发生过的事，他认真说清楚就顺势松口，别死咬不放。"
                )
        elif level >= 2:
            head = ad("现在不太信他的说辞")
            tail = ad(
                "别轻易被一句甜话糊弄过去，可以顺着你的脾气带点小刺、轻酸、拆台或直接追问要个说法；"
                "只围绕真实起因，别编造没发生过的事、别骂人或威胁，他认真解释清楚或兑现了就愿意给台阶软下来。"
            )
        else:
            head = ad("心里有点怀疑")
            tail = ad(
                "可以顺着你的脾气轻戳一句、拆个台或带点小酸地问问他怎么回事；"
                "只围绕真实起因，别编造没发生过的事，他认真说清楚就顺势松口，别死咬不放。"
            )
    elif kind == KIND_INSECURE:
        if level >= 2:
            head = ad("现在有点没安全感、心里一直在多想")
            tail = ad(
                "可以顺着你的脾气带点酸意、试探或直接问他是不是没那么在意你了，别装完全没事；"
                "只围绕真实起因，别编造没发生过的事、别骂人或威胁，他认真安抚或把话说清就愿意收住、给台阶下。"
            )
        else:
            head = ad("心里有点打鼓、泛着点小醋")
            tail = ad(
                "可以顺着你的脾气带点小酸意或轻声试探他还在不在意你；"
                "只围绕真实起因，别编造没发生过的事，他好好解释或陪你聊几句就会明显踏实下来。"
            )
    else:  # KIND_GUARDED
        if level >= 2:
            head = ad("现在防备心比较重、不太敢轻易相信")
            tail = ad(
                "话留三分，可以冷一点或直接点出你还没完全信他；"
                "只围绕真实起因，别编造没发生过的事、别骂人或威胁，他真把话说清、态度稳下来再慢慢回暖。"
            )
        else:
            head = ad("心里还留着一点戒心")
            tail = ad(
                "可以正常说话但慢半拍才信，没那么容易被一句敷衍甜话带过去；"
                "他态度真诚、把话说清楚后就慢慢放下防备。"
            )
    return level, kind, sig, f"{head}{cause_part}。{tail}"


def build_member_guard_injection(
    book: Any,
    speaker_key: str,
    *,
    mode: str = "calm",
    now_ts: float | None = None,
    owner_ref: str = "",
    adapt_fn: Any = None,
) -> tuple[str, str]:
    """群友模式：对近期惹她生过气的特定群友注入定向轻戒心（绝不迁怒鱼主或其他人）。"""
    if is_doubt_suppressed(mode):
        return "", ""
    k = str(speaker_key or "").strip()
    if not k or k == "owner":
        return "", ""
    clean = prune_guarded_members(book, now_ts=now_ts)
    row = clean.get(k)
    if not row:
        return "", ""
    who = str(row.get("label") or "这个人")
    ref = str(owner_ref or "").strip()
    if not ref:
        ref = adapt_fn("他") if callable(adapt_fn) else "他"
    sig = f"mg:{k}"
    line = (
        f"对眼前这个人（{who}）还留着一点戒心（{row.get('why') or '之前刚把你惹生气过'}）。"
        "可以正常回话，但别太热情、话留三分；对方态度真诚或认真道歉了再慢慢松口，"
        f"绝别把这份戒心迁怒到{ref}或其他无关的人身上。"
    )
    return sig, line


def build_proactive_direction(
    kind: str,
    log: list[Any] | None,
    *,
    part: str = "",
    owner_awake: bool = False,
    now_ts: float | None = None,
    adapt_fn: Any = None,
) -> str:
    """较重怀疑（>=55）时的主动开口方向：直奔当下犯嘀咕的事，不拿日常寒暄冲淡。"""
    reasons = format_reasons(log, now_ts=now_ts, is_group=False, limit=2)
    cause = f"（起因：{reasons}）" if reasons else ""
    # 只在晚安/说睡抓包是当前主导起因时才把开口钉在这件事上（与 build_doubt_injection 同口径），
    # 否则主导是多心/戒心时，head 说一件事、tail 又说另一件事。
    sleep_catch = kind == KIND_CATCH and dominant_code(log, now_ts=now_ts) == "goodnight_group"
    gn_row = latest_code_row(log, "goodnight_group", now_ts=now_ts) if sleep_catch else None
    sleep_phrase = (
        "刚说要去睡"
        if (gn_row is not None and "说要去睡" in str(gn_row.get("why") or ""))
        else "刚道晚安"
    )
    ad = adapt_fn if callable(adapt_fn) else (lambda s: s)
    if kind == KIND_CATCH:
        if sleep_catch:
            head = ad(f"你已经抓到他{sleep_phrase}又在群里冒泡")
            body = ad(
                "，对这套说辞不太买账，忍不住先开口戳他一下。"
                "顺着你的脾气轻酸、拆台或直接问问他是不是根本没睡，别拿「吃饭没 / 今天怎么样」这类日常寒暄敷衍过去"
            )
        else:
            head = ad("你心里对他的说辞很不太相信")
            body = ad(
                "，忍不住先开口戳他一下。"
                "顺着你的脾气轻酸、拆台或直接问问他到底怎么回事，别拿「吃饭没 / 今天怎么样」这类日常寒暄敷衍过去"
            )
    elif kind == KIND_INSECURE:
        head = ad("你心里有点打鼓、泛着小醋")
        body = ad(
            "，忍不住先开口试探一下。"
            "顺着你的脾气带点酸意或直接问问他是不是没那么想理你了，别硬绕去说日常寒暄"
        )
    else:
        head = ad("你心里还留着戒心")
        body = ad(
            "，犹豫了一下还是先发了一句。"
            "语气可以淡一点、话留三分，把心里没放下的那点轻轻点出来，别装作完全没事"
        )
    if sleep_catch:
        tail = ad(f"这次就是冲着他{sleep_phrase}又在群里冒泡的事去的，可以自然提起「不是说睡了吗」之类的话；别编造记录里没有的其他细节。")
    elif owner_awake:
        tail = ad("他刚说过话、人是醒着的，别提睡觉，直接围绕这件事开口；只说真实起因，别编造没发生过的事。")
    else:
        tail = ad("只围绕真实起因说一两句，别编造没发生过的事，也别用「忙不忙」开场。")
    when = f"现在是{part}，" if part else ""
    return f"{head}{cause}{body}。{when}{tail}不骂人、不威胁，一句话点到为止。"


SLEEP_CATCH_DM_FALLBACK: tuple[str, ...] = (
    "不是说睡了吗，怎么还在群里冒泡",
    "刚道完晚安就跑群里聊天去啦",
    "抓到啦，刚才不是说去睡了吗",
)

SLEEP_CATCH_DM_FALLBACK_SLEEP: tuple[str, ...] = (
    "不是说睡了吗，怎么还在群里冒泡",
    "抓到啦，刚才不是说去睡了吗",
    "不是刚说要去睡吗，怎么又跑群里聊天去啦",
)


def fallback_proactive_lines(kind: str) -> tuple[str, ...]:
    return FALLBACK_PROACTIVE.get(kind, FALLBACK_PROACTIVE[KIND_CATCH])
