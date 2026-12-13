"""外部活动锚点适配层：纯 getattr 探测，不 import 任何外部插件。

职责：
1. 通用外部活动协议：支持任何实现 `fish_heart_recent_activities(...)` 的外部插件；
2. 内置 `astrbot_plugin_bilibili_ai_bot` 只读适配：读取她正在做的事（now_doing）
   与近期看过的视频、追过的番、发过的动态、发过的主动评论（过滤失败项、跳过陌生网友评论与私密数据）；
3. 注入消毒、保鲜期与作息一致性过滤、去重排序，以及主动开口提示词与防播报自检。

约定：
- 仅使用 Python 标准库与 `from astrbot.api import logger`，零第三方依赖；
- 不 import 目标插件模块，不缓存插件实例（兼容热重载）；
- 任何探测或读取异常一律降级为空，绝不阻塞心跳或主动消息。

本文件改编自 astrbot_plugin_fish_heart v0.5.8（MIT License，Copyright (c) 2026 LLL, Vivy33），
已按 humanoid_core Pro 的分层架构修改：状态改由本插件的 user_state 持有，
外部依赖（情绪 / 日程 / 记忆 / 代词适配）改由调用方注入。原始许可见仓库根 LICENSE。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import inspect
import re
import time
from typing import Any

from astrbot.api import logger

#: 外部活动保鲜窗口（小时）：超过该时长不再当作“刚做过的事”主动提起
ACTIVITY_FRESH_HOURS = 12.0

#: 已提及外部活动指纹的保留条数（存于 state["external_activity_seen"]，老档平滑兼容）
ACTIVITY_HISTORY_KEEP = 24

#: 有新鲜未聊过的外部活动时，主动说话抽中外部近况线的概率（避免变成“播报机器人”）
ACTIVITY_LANE_PICK_PROB = 0.45

#: 调用外部协议方法的超时秒数
ACTIVITY_CALL_TIMEOUT_SEC = 2.0

#: 外部活动背景块字数预算
ACTIVITY_BLOCK_MAX_CHARS = 320

ACTIVITY_BLOCK_HEADER = "【你刚才在别处真实做过的事（可自然聊起，非必须复述）】"
ACTIVITY_BLOCK_FOOTER = "【以上为你真实的近期经历结束】"

#: 内置适配的外部插件候选名（留空白名单时按此顺序优先探测）
BUILTIN_CANDIDATE_NAMES: tuple[str, ...] = (
    "astrbot_plugin_bilibili_ai_bot",
)

_KIND_CN: dict[str, str] = {
    "watch": "看了个视频",
    "bangumi": "追了番",
    "dynamic": "发了条动态",
    "comment": "顺手评了条视频",
    "doing": "正在做",
    "activity": "近况",
}

_BILIBOT_DOING_LABELS: dict[str, str] = {
    "proactive": "刷视频",
    "bangumi": "追番",
    "dynamic": "写动态",
    "dynamic_watch": "看关注动态",
    "special_follow": "看特别关注",
}

_ZERO_WIDTH_RE = re.compile(
    r"[\u200b\u200c\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff"
    r"\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)
_SYS_REMINDER_RE = re.compile(r"</?system_reminder[^>]*>", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\u4e00-\u9fff<>\"'（）()【】\[\]]+", re.IGNORECASE)
_BVID_RE = re.compile(r"(?<![0-9A-Za-z_])BV[0-9A-Za-z]{8,12}(?![0-9A-Za-z_])")
_UID_RE = re.compile(r"(?<![0-9A-Za-z_])UID\s*[:：]?\s*\d{4,}(?![0-9])", re.IGNORECASE)
_CRED_RE = re.compile(
    r"(?<![0-9A-Za-z_])(?:SESSDATA|bili_jct|DedeUserID|ac_time_value)\s*=\s*"
    r"[^\s\u4e00-\u9fff;；\"'<>()（）【】\[\]]+",
    re.IGNORECASE,
)
_ROBOTIC_SCORE_RE = re.compile(
    r"(?:(?:打了?|评了?|给了?)\s*\d+(?:\.\d+)?\s*分|"
    r"评分(?:是|为|有)?\s*\d+(?:\.\d+)?|"
    r"(?<![\d.])\d+(?:\.\d+)?\s*/\s*10(?![\d]))"
)
_ACTION_CLEAN_MAP: tuple[tuple[str, str], ...] = (
    ("投币", "投了币"),
    ("收藏", "收藏了"),
    ("点赞", "点了赞"),
    ("关注", "顺手关注了UP"),
    ("评论", "留了句评论"),
)
_OVERVIEW_LINE_RE = re.compile(r"^\s*\[(\d{1,2}:\d{2}(?::\d{2})?)\]\s*(.+)$")
_OVERVIEW_WATCH_RE = re.compile(r"^「([^」]+)」\s*(?:(\d+(?:\.\d+)?|\?)分)?\s*(.*)$")
_OVERVIEW_BANGUMI_RE = re.compile(r"^《([^》]+)》\s*第(\S+)话\s*(?:(\d+(?:\.\d+)?|\?)分)?\s*(.*)$")
_OVERVIEW_MOOD_RE = re.compile(
    r"^(?:([^\u4e00-\u9fffA-Za-z0-9\s?？]+\s*[\u4e00-\u9fff]{1,6}|[\u4e00-\u9fff]{1,6})(?:\s+(.*))?)$"
)
_DOING_BOOK_TITLE_RE = re.compile(r"《([^》]+)》")
_BANGUMI_BRACKET_TITLE_RE = re.compile(r"^《([^《》]+)》\s*(第\S+话.*)$")
_UNKNOWN_MOODS = frozenset({"未知", "无", "暂无", "none", "unknown", "null", "n/a"})


@dataclass
class ActivityEntry:
    """规范化后的单条外部活动锚点。"""

    activity_id: str
    source: str
    kind: str
    title: str
    summary: str
    mood: str
    ts: float
    ongoing: bool = False
    owner_related: bool = False
    score: float | None = None
    actions: tuple[str, ...] = ()
    owner_note: str = ""


def sanitize_text(raw: Any, max_len: int = 96) -> str:
    """消毒不可信外部文本：去控制字符/标签/URL/BV号/凭据/标题标记，并限长。"""
    if raw is None:
        return ""
    try:
        text = str(raw)
    except Exception:
        return ""
    text = _ZERO_WIDTH_RE.sub("", text)
    text = _SYS_REMINDER_RE.sub("", text)
    text = _CRED_RE.sub("", text)
    text = _URL_RE.sub("", text)
    text = _BVID_RE.sub("", text)
    text = _UID_RE.sub("", text)
    for marker in (
        ACTIVITY_BLOCK_HEADER,
        ACTIVITY_BLOCK_FOOTER,
        "过往长期记忆（背景，不是最近对话）",
        "以上是过往长期记忆",
        "你此刻的心境",
        "称呼规则：",
        "边界：",
    ):
        text = text.replace(marker, "")
    text = re.sub(
        r"(?m)^(\s*)(#+)",
        lambda m: m.group(1) + "＃" * len(m.group(2)),
        text,
    )
    text = re.sub(r"\s+", " ", text.replace("\r", " ").replace("\n", " ")).strip()
    if max_len > 0 and len(text) > max_len:
        text = text[: max(1, max_len - 1)].rstrip() + "…"
    return text


def _short_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", errors="ignore")).hexdigest()[:10]


def _coerce_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _parse_stamp(raw: Any, now_dt: datetime) -> float:
    """把外部插件常见的时间戳（float/int/ISO/`YYYY-MM-DD HH:MM[:SS]`）转为 unix 秒。"""
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        num = _coerce_float(raw)
        if num is None or num <= 0.0:
            return 0.0
        # 兼容毫秒时间戳
        if num > 1e12:
            num /= 1000.0
        return num
    s = str(raw).strip()
    if not s:
        return 0.0
    num = _coerce_float(s)
    if num is not None and num > 1e8:
        return num / 1000.0 if num > 1e12 else num
    tz = now_dt.tzinfo
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            dt = datetime.strptime(s[:19], fmt)
            if tz is not None:
                dt = dt.replace(tzinfo=tz)
            return dt.timestamp()
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None and tz is not None:
            dt = dt.replace(tzinfo=tz)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _normalize_activity_title(raw: Any, max_len: int = 56) -> str:
    """消毒并规范化外部作品标题，避免外层自带《...》在拼装时产生双书名号。"""
    t = sanitize_text(raw, max_len=0)
    if not t:
        return ""
    m = _BANGUMI_BRACKET_TITLE_RE.match(t)
    if m:
        return sanitize_text(f"{m.group(1).strip()} {m.group(2).strip()}", max_len=max_len)
    if t.startswith("《") and t.endswith("》") and "》" not in t[1:-1]:
        t = t[1:-1].strip()
    return sanitize_text(t, max_len=max_len)


def _clean_actions(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple, set)):
        return ()
    out: list[str] = []
    for item in raw:
        txt = str(item or "")
        # 「📢评论区推荐给主人 / ✉️私信推荐给主人 / 💬QQ推荐给主人」归属 owner_related，不当作普通评论动作
        if "推荐给主人" in txt:
            continue
        for key, label in _ACTION_CLEAN_MAP:
            if key in txt and label not in out:
                out.append(label)
    return tuple(out[:3])


def _clean_mood(raw: Any) -> str:
    txt = sanitize_text(raw, max_len=24)
    # 去掉前缀 emoji 与多余符号，保留自然中文情绪词；过滤「未知」等占位值
    txt = re.sub(r"^[^\u4e00-\u9fffA-Za-z0-9]+", "", txt).strip()
    if txt.lower() in _UNKNOWN_MOODS:
        return ""
    return txt[:16]


def _split_overview_mood_review(tail: str) -> tuple[str, str]:
    """拆分 activity_overview 行尾的「[emoji ]心情 感想」文本，兼容带空格的表情心情与 `?` 占位。"""
    s = str(tail or "").strip()
    if not s or s == "?":
        return "", ""
    if s.startswith("? "):
        return "", sanitize_text(s[2:], max_len=96)
    m = _OVERVIEW_MOOD_RE.match(s)
    if m:
        mood = _clean_mood(m.group(1))
        review = sanitize_text(m.group(2) or "", max_len=96)
        return mood, review
    return "", sanitize_text(s, max_len=96)


def has_activity_protocol(plugin: Any) -> bool:
    """外部插件是否实现了通用外部活动协议 `fish_heart_recent_activities`。"""
    return callable(getattr(plugin, "fish_heart_recent_activities", None))


async def _call_maybe_async(fn: Any, *args: Any, timeout: float = ACTIVITY_CALL_TIMEOUT_SEC, **kwargs: Any) -> Any:
    result = fn(*args, **kwargs)
    if inspect.isawaitable(result):
        try:
            asyncio.get_running_loop()
            return await asyncio.wait_for(result, timeout=timeout)
        except RuntimeError:
            return await result
    return result


def _call_with_accepted_kwargs(fn: Any, candidates: dict[str, Any]) -> dict[str, Any]:
    """按函数签名过滤可选关键字参数，避免外部协议方法只声明部分参数时报错。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidates)
    return {
        k: v
        for k, v in candidates.items()
        if k in params and params[k].kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }


def _normalize_protocol_items(raw: Any, now_dt: datetime, default_source: str = "外部活动") -> list[ActivityEntry]:
    if raw is None:
        return []
    now_ts = now_dt.timestamp()
    if isinstance(raw, str):
        summary = sanitize_text(raw, max_len=96)
        if not summary:
            return []
        day = now_dt.strftime("%Y-%m-%d")
        return [
            ActivityEntry(
                activity_id=f"proto:str:{day}:{_short_hash(summary)}",
                source=sanitize_text(default_source, max_len=16) or "外部活动",
                kind="activity",
                title="",
                summary=summary,
                mood="",
                ts=now_ts,
                ongoing=False,
            )
        ]
    if isinstance(raw, Mapping):
        seq = raw.get("items") if isinstance(raw.get("items"), (list, tuple)) else raw.get("activities")
        if not isinstance(seq, (list, tuple)):
            seq = [raw]
    elif isinstance(raw, (list, tuple)):
        seq = list(raw)
    else:
        return []

    out: list[ActivityEntry] = []
    for item in seq[:16]:
        if isinstance(item, ActivityEntry):
            title_e = sanitize_text(item.title, max_len=56)
            summary_e = sanitize_text(item.summary, max_len=96)
            if not title_e and not summary_e:
                continue
            out.append(
                ActivityEntry(
                    activity_id=sanitize_text(item.activity_id, max_len=80),
                    source=sanitize_text(item.source or default_source, max_len=16) or "外部活动",
                    kind=item.kind if item.kind in _KIND_CN else "activity",
                    title=title_e,
                    summary=summary_e,
                    mood=_clean_mood(item.mood),
                    ts=float(item.ts or 0.0),
                    ongoing=bool(item.ongoing),
                    owner_related=bool(item.owner_related),
                    score=_coerce_float(item.score),
                    actions=_clean_actions(item.actions),
                )
            )
            continue
        if isinstance(item, str):
            summary = sanitize_text(item, max_len=96)
            if not summary:
                continue
            out.append(
                ActivityEntry(
                    activity_id=f"proto:str:{now_dt.strftime('%Y-%m-%d')}:{_short_hash(summary)}",
                    source=sanitize_text(default_source, max_len=16) or "外部活动",
                    kind="activity",
                    title="",
                    summary=summary,
                    mood="",
                    ts=now_ts,
                )
            )
            continue
        if not isinstance(item, Mapping):
            continue
        title = sanitize_text(item.get("title") or item.get("name"), max_len=56)
        summary = sanitize_text(
            item.get("summary") or item.get("review") or item.get("detail") or item.get("text"),
            max_len=96,
        )
        if not title and not summary:
            continue
        source = sanitize_text(item.get("source") or default_source, max_len=16) or "外部活动"
        raw_kind = str(item.get("kind") or item.get("type") or "activity").strip().lower()
        kind = raw_kind if raw_kind in _KIND_CN else "activity"
        ongoing = bool(item.get("ongoing"))
        raw_ts = item.get("ts") if item.get("ts") is not None else item.get("time")
        has_raw_ts = raw_ts is not None and str(raw_ts).strip() != ""
        parsed_ts = _parse_stamp(raw_ts, now_dt) if has_raw_ts else 0.0
        if has_raw_ts and parsed_ts <= 0.0 and not ongoing:
            # 显式传了无法解析的坏时间戳（非进行中），直接跳过，绝不伪造为“刚刚”
            continue
        ts = parsed_ts if parsed_ts > 0.0 else now_ts
        raw_id = str(item.get("id") or item.get("activity_id") or "").strip()
        if raw_id:
            aid = f"proto:{sanitize_text(raw_id, max_len=64)}"
        elif parsed_ts > 0.0:
            aid = f"proto:{kind}:{_short_hash(f'{source}|{title}|{summary}|{int(parsed_ts // 300)}')}"
        else:
            # 无显式时间戳时用纯内容稳定哈希，避免每 5 分钟漂移导致重复刷屏
            aid = f"proto:{kind}:{_short_hash(f'{source}|{title}|{summary}')}"
        out.append(
            ActivityEntry(
                activity_id=aid,
                source=source,
                kind=kind,
                title=title,
                summary=summary,
                mood=_clean_mood(item.get("mood")),
                ts=ts,
                ongoing=ongoing,
                owner_related=bool(item.get("owner_related")),
                score=_coerce_float(item.get("score")),
                actions=_clean_actions(item.get("actions")),
            )
        )
    return out


async def fetch_from_protocol(
    plugin: Any,
    *,
    now_dt: datetime,
    since_ts: float,
    limit: int = 8,
    umo: str = "",
    is_group: bool = False,
    timeout: float = ACTIVITY_CALL_TIMEOUT_SEC,
) -> list[ActivityEntry]:
    """调用外部插件实现的 `fish_heart_recent_activities` 协议。"""
    fn = getattr(plugin, "fish_heart_recent_activities", None)
    if not callable(fn):
        return []
    kwargs = _call_with_accepted_kwargs(
        fn,
        {
            "since_ts": float(since_ts),
            "limit": int(limit),
            "umo": str(umo or ""),
            "is_group": bool(is_group),
            "now_ts": float(now_dt.timestamp()),
        },
    )
    try:
        raw = await _call_maybe_async(fn, timeout=timeout, **kwargs)
    except Exception as e:
        logger.debug("[鱼的心] 外部活动协议调用失败: %s", e)
        return []
    return _normalize_protocol_items(raw, now_dt=now_dt)


class BiliBotActivityAdapter:
    """内置只读适配器：对接 `astrbot_plugin_bilibili_ai_bot`（纯 getattr，零 import）。"""

    name = "bilibili_ai_bot"

    @staticmethod
    def matches(plugin: Any) -> bool:
        if plugin is None:
            return False
        logs = getattr(plugin, "activity_logs", None)
        if logs is not None and any(
            getattr(logs, attr, None) is not None
            for attr in ("watch", "bangumi", "dynamic", "proactive")
        ):
            return True
        now_doing = getattr(plugin, "now_doing", None)
        if now_doing is not None and (
            callable(getattr(now_doing, "describe", None))
            or isinstance(getattr(now_doing, "_items", None), Mapping)
        ):
            return True
        mem_api = getattr(plugin, "memory_api", None)
        if mem_api is not None and callable(getattr(mem_api, "activity_overview", None)):
            return True
        return False

    @staticmethod
    def _read_log_days(log_obj: Any, days: tuple[str, ...]) -> list[dict]:
        if log_obj is None:
            return []
        on_day = getattr(log_obj, "on_day", None)
        rows: list[dict] = []
        if callable(on_day):
            for day in days:
                try:
                    part = on_day(day)
                    if isinstance(part, list):
                        rows.extend(item for item in part if isinstance(item, dict))
                except Exception:
                    continue
            return rows
        recent = getattr(log_obj, "recent", None)
        if callable(recent):
            try:
                part = recent()
                if isinstance(part, list):
                    return [item for item in part if isinstance(item, dict)]
            except Exception:
                return []
        return []

    def _read_now_doing(self, plugin: Any, now_dt: datetime) -> list[ActivityEntry]:
        now_doing = getattr(plugin, "now_doing", None)
        if now_doing is None:
            return []
        now_ts = now_dt.timestamp()
        out: list[ActivityEntry] = []
        items = getattr(now_doing, "_items", None)
        if isinstance(items, Mapping) and items:
            for kind, info in items.items():
                if not isinstance(info, Mapping):
                    continue
                k = str(kind or "").strip()
                if k not in _BILIBOT_DOING_LABELS:
                    continue
                stage = sanitize_text(info.get("stage"), max_len=48)
                title = sanitize_text(info.get("title"), max_len=56)
                episode = sanitize_text(info.get("episode"), max_len=24)
                if episode and title and episode not in title:
                    title = sanitize_text(f"{title} {episode}", max_len=56)
                # 没有具体作品/内容名的泛化阶段（如“正在挑选视频 / 正在看有没有新视频”）聊起来空洞，跳过
                if not title:
                    continue
                label = _BILIBOT_DOING_LABELS[k]
                summary = stage if stage else f"正在{label}"
                aid = f"bilibot:doing:{k}:{_short_hash(title or summary)}"
                out.append(
                    ActivityEntry(
                        activity_id=aid,
                        source="B站",
                        kind="doing",
                        title=title,
                        summary=summary,
                        mood="",
                        ts=now_ts,
                        ongoing=True,
                    )
                )
            return out
        describe = getattr(now_doing, "describe", None)
        if callable(describe):
            try:
                desc = sanitize_text(describe(_BILIBOT_DOING_LABELS), max_len=96)
            except Exception:
                desc = ""
            m_title = _DOING_BOOK_TITLE_RE.search(desc) if desc else None
            # 与 _items 路径对齐：describe() 回退仅在带具体作品名（《...》）时纳入，过滤泛化空阶段
            if desc and m_title:
                title = sanitize_text(m_title.group(1), max_len=56)
                out.append(
                    ActivityEntry(
                        activity_id=f"bilibot:doing:desc:{_short_hash(title)}",
                        source="B站",
                        kind="doing",
                        title=title,
                        summary=desc,
                        mood="",
                        ts=now_ts,
                        ongoing=True,
                    )
                )
        return out

    def _read_structured_logs(self, plugin: Any, now_dt: datetime) -> list[ActivityEntry]:
        logs = getattr(plugin, "activity_logs", None)
        if logs is None:
            return []
        today = now_dt.strftime("%Y-%m-%d")
        if now_dt.hour < int(ACTIVITY_FRESH_HOURS):
            yesterday = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
            days: tuple[str, ...] = (yesterday, today)
        else:
            days = (today,)

        out: list[ActivityEntry] = []
        watch_by_bvid: dict[str, ActivityEntry] = {}
        bangumi_by_key: dict[str, ActivityEntry] = {}

        # 1) 看过的视频（跳过评价失败、旧版 0 分失败项或无标题/无评分无感想的残缺条目）
        for item in self._read_log_days(getattr(logs, "watch", None), days):
            if str(item.get("evaluation_status") or "").lower() == "failed":
                continue
            if str(item.get("comment") or "").strip() == "评价失败":
                continue
            title = _normalize_activity_title(item.get("title"), max_len=56)
            score = _coerce_float(item.get("score"))
            if score is not None and score <= 0.0:
                continue
            review = sanitize_text(item.get("review") or item.get("score_reason"), max_len=96)
            if not title or (score is None and not review):
                continue
            ts = _parse_stamp(item.get("time"), now_dt)
            if ts <= 0.0:
                continue
            bvid = str(item.get("bvid") or "").strip()
            aid = (
                f"bilibot:bvid:{bvid}"
                if bvid
                else f"bilibot:watch:{_short_hash(title + str(item.get('time') or '')[:16])}"
            )
            raw_actions = item.get("actions")
            sent_to_owner = bool(str(item.get("recommended_at") or "").strip()) or (
                isinstance(raw_actions, (list, tuple, set))
                and any("推荐给主人" in str(a or "") for a in raw_actions)
            )
            from_owner = str(item.get("source") or "").strip() == "owner_recommend"
            entry = ActivityEntry(
                activity_id=aid,
                source="B站",
                kind="watch",
                title=title,
                summary=review,
                mood=_clean_mood(item.get("mood")),
                ts=ts,
                ongoing=False,
                owner_related=(sent_to_owner or from_owner),
                score=score,
                actions=_clean_actions(raw_actions),
                owner_note="你刚还推荐给了他" if sent_to_owner else "",
            )
            out.append(entry)
            if bvid:
                watch_by_bvid[bvid] = entry

        # 2) 看过的番剧
        for item in self._read_log_days(getattr(logs, "bangumi", None), days):
            if str(item.get("evaluation_status") or "").lower() == "failed":
                continue
            if str(item.get("comment") or "").strip() in ("评价失败", "看番出错"):
                continue
            raw_title = _normalize_activity_title(item.get("title"), max_len=44)
            if not raw_title:
                continue
            ep = str(item.get("ep_index") or "").strip()
            score = _coerce_float(item.get("score"))
            if score is not None and score <= 0.0:
                continue
            review = sanitize_text(item.get("review") or item.get("score_reason"), max_len=96)
            if score is None and not review:
                continue
            ts = _parse_stamp(item.get("time"), now_dt)
            if ts <= 0.0:
                continue
            title = sanitize_text(f"{raw_title} 第{ep}话" if ep else raw_title, max_len=56)
            aid = f"bilibot:bangumi:{_short_hash(raw_title)}:{ep or int(ts // 3600)}"
            b_entry = ActivityEntry(
                activity_id=aid,
                source="B站",
                kind="bangumi",
                title=title,
                summary=review,
                mood=_clean_mood(item.get("mood")),
                ts=ts,
                ongoing=False,
                score=score,
                actions=_clean_actions(item.get("actions")),
            )
            out.append(b_entry)
            bangumi_by_key[title.casefold()] = b_entry

        # 3) 发过的动态（跳过评论同步转发与周报/日报自动汇总，避免重复和统计腔）
        for item in self._read_log_days(getattr(logs, "dynamic", None), days):
            if (
                bool(item.get("comment_sync"))
                or bool(item.get("weekly"))
                or bool(item.get("daily_summary"))
            ):
                continue
            content = sanitize_text(item.get("content") or item.get("text"), max_len=96)
            if not content:
                continue
            ts = _parse_stamp(item.get("time"), now_dt)
            if ts <= 0.0:
                continue
            video_title = _normalize_activity_title(item.get("video_title"), max_len=56)
            aid = f"bilibot:dynamic:{str(item.get('time') or '')[:16]}:{_short_hash(content)}"
            out.append(
                ActivityEntry(
                    activity_id=aid,
                    source="B站",
                    kind="dynamic",
                    title=video_title,
                    summary=content,
                    mood="",
                    ts=ts,
                    ongoing=False,
                )
            )

        # 4) 发过的主动评论（不读 reply，避免泄露 B 站陌生网友评论或与 TellOwner 撞车；
        #    同 bvid 与 watch 合并、同番剧集数与 bangumi 合并，避免同一作品被聊两次）
        for item in self._read_log_days(getattr(logs, "proactive", None), days):
            title = _normalize_activity_title(item.get("title"), max_len=56)
            comment = sanitize_text(item.get("comment"), max_len=96)
            if not comment and not title:
                continue
            ts = _parse_stamp(item.get("time"), now_dt)
            if ts <= 0.0:
                continue
            bvid = str(item.get("bvid") or "").strip()
            if bvid and bvid in watch_by_bvid:
                w_entry = watch_by_bvid[bvid]
                if "留了句评论" not in w_entry.actions:
                    w_entry.actions = tuple((*w_entry.actions, "留了句评论")[:3])
                if not w_entry.summary and comment:
                    w_entry.summary = comment
                continue
            if title and title.casefold() in bangumi_by_key:
                b_entry = bangumi_by_key[title.casefold()]
                if "留了句评论" not in b_entry.actions:
                    b_entry.actions = tuple((*b_entry.actions, "留了句评论")[:3])
                if not b_entry.summary and comment:
                    b_entry.summary = comment
                continue
            aid = (
                f"bilibot:bvid:{bvid}"
                if bvid
                else f"bilibot:comment:{_short_hash(title + comment)}"
            )
            out.append(
                ActivityEntry(
                    activity_id=aid,
                    source="B站",
                    kind="comment",
                    title=title,
                    summary=comment,
                    mood="",
                    ts=ts,
                    ongoing=False,
                )
            )

        return out

    def _read_overview_fallback(self, plugin: Any, now_dt: datetime) -> list[ActivityEntry]:
        mem_api = getattr(plugin, "memory_api", None)
        overview_fn = getattr(mem_api, "activity_overview", None) if mem_api is not None else None
        if not callable(overview_fn):
            return []
        today = now_dt.strftime("%Y-%m-%d")
        if now_dt.hour < int(ACTIVITY_FRESH_HOURS):
            yesterday = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
            days: tuple[str, ...] = (yesterday, today)
        else:
            days = (today,)

        out: list[ActivityEntry] = []
        for day in days:
            try:
                text = str(overview_fn(day) or "")
            except Exception:
                continue
            if not text or "没有任何活动记录" in text:
                continue

            section = ""
            day_watch_entries: list[ActivityEntry] = []
            day_bangumi_by_key: dict[str, ActivityEntry] = {}
            day_comment_sigs: set[tuple[str, str]] = set()
            for line in text.splitlines():
                s = line.strip()
                if not s:
                    continue
                m = _OVERVIEW_LINE_RE.match(s)
                if not m:
                    # 仅对非条目行（不以 [HH:MM] / [HH:MM:SS] 开头）识别段落标题，
                    # 防止视频标题/感想或陌生网友回复里出现「动态」「看了视频」等词劫持段落。
                    if "看了" in s and "视频" in s:
                        section = "watch"
                    elif "看了" in s and "番剧" in s:
                        section = "bangumi"
                    elif "回复了" in s and "评论" in s:
                        section = "reply"  # 跳过陌生网友回复，防隐私串台
                    elif "主动评论" in s:
                        section = "comment"
                    elif "动态" in s:
                        section = "dynamic"
                    continue
                if section not in ("watch", "bangumi", "comment", "dynamic"):
                    continue
                hhmmss, rest = m.group(1), m.group(2).strip()
                ts = _parse_stamp(f"{day} {hhmmss}", now_dt)
                if ts <= 0.0:
                    continue
                if section == "watch":
                    mw = _OVERVIEW_WATCH_RE.match(rest)
                    if not mw:
                        continue
                    score_raw = mw.group(2)
                    if score_raw == "?":
                        continue
                    score = _coerce_float(score_raw)
                    if score is not None and score <= 0.0:
                        continue
                    title = _normalize_activity_title(mw.group(1), max_len=56)
                    mood, review = _split_overview_mood_review(mw.group(3))
                    if not title or (score is None and not review):
                        continue
                    w_entry = ActivityEntry(
                        activity_id=f"bilibot:ov:watch:{day}:{hhmmss[:5]}:{_short_hash(title)}",
                        source="B站",
                        kind="watch",
                        title=title,
                        summary=review,
                        mood=mood,
                        ts=ts,
                        score=score,
                    )
                    out.append(w_entry)
                    day_watch_entries.append(w_entry)
                elif section == "bangumi":
                    mb = _OVERVIEW_BANGUMI_RE.match(rest)
                    if not mb:
                        continue
                    score_raw = mb.group(3)
                    if score_raw == "?":
                        continue
                    score = _coerce_float(score_raw)
                    if score is not None and score <= 0.0:
                        continue
                    b_title = sanitize_text(f"{mb.group(1)} 第{mb.group(2)}话", max_len=56)
                    mood, review = _split_overview_mood_review(mb.group(4))
                    if not b_title or (score is None and not review):
                        continue
                    b_entry = ActivityEntry(
                        activity_id=f"bilibot:ov:bangumi:{day}:{hhmmss[:5]}:{_short_hash(b_title)}",
                        source="B站",
                        kind="bangumi",
                        title=b_title,
                        summary=review,
                        mood=mood,
                        ts=ts,
                        score=score,
                    )
                    out.append(b_entry)
                    day_bangumi_by_key[b_title.casefold()] = b_entry
                elif section == "dynamic":
                    content = sanitize_text(rest, max_len=96)
                    if content:
                        # 跳过同分钟与主动评论正文完全一致的评论同步动态（comment_sync）
                        if (hhmmss[:5], content) in day_comment_sigs:
                            continue
                        out.append(
                            ActivityEntry(
                                activity_id=f"bilibot:ov:dynamic:{day}:{hhmmss[:5]}:{_short_hash(content)}",
                                source="B站",
                                kind="dynamic",
                                title="",
                                summary=content,
                                mood="",
                                ts=ts,
                            )
                        )
                elif section == "comment":
                    mc = re.match(r"^「([^」]*)」\s*(.*)$", rest)
                    title = _normalize_activity_title(mc.group(1) if mc else "", max_len=56)
                    comment = sanitize_text(mc.group(2) if mc else rest, max_len=96)
                    if comment:
                        day_comment_sigs.add((hhmmss[:5], comment))
                    if not (title or comment):
                        continue
                    # 合并到当天同标题的番剧或视频条目，避免重复且补全番剧总览缺失的感想
                    merged_target: ActivityEntry | None = None
                    if title:
                        t_key = title.casefold()
                        merged_target = day_bangumi_by_key.get(t_key)
                        if merged_target is None:
                            for we in day_watch_entries:
                                w_key = we.title.casefold()
                                if t_key == w_key or (len(t_key) >= 10 and w_key.startswith(t_key)):
                                    merged_target = we
                                    break
                    if merged_target is not None:
                        if "留了句评论" not in merged_target.actions:
                            merged_target.actions = tuple((*merged_target.actions, "留了句评论")[:3])
                        if not merged_target.summary and comment:
                            merged_target.summary = comment
                        continue
                    out.append(
                        ActivityEntry(
                            activity_id=f"bilibot:ov:comment:{day}:{hhmmss[:5]}:{_short_hash(title + comment)}",
                            source="B站",
                            kind="comment",
                            title=title,
                            summary=comment,
                            mood="",
                            ts=ts,
                        )
                    )
        return out

    def fetch(self, plugin: Any, *, now_dt: datetime) -> list[ActivityEntry]:
        entries: list[ActivityEntry] = []
        try:
            entries.extend(self._read_now_doing(plugin, now_dt))
        except Exception as e:
            logger.debug("[鱼的心] 读取 BiliBot now_doing 失败: %s", e)
        structured: list[ActivityEntry] = []
        try:
            structured = self._read_structured_logs(plugin, now_dt)
            entries.extend(structured)
        except Exception as e:
            logger.debug("[鱼的心] 读取 BiliBot activity_logs 失败: %s", e)
        if not structured:
            try:
                entries.extend(self._read_overview_fallback(plugin, now_dt))
            except Exception as e:
                logger.debug("[鱼的心] 读取 BiliBot activity_overview 兜底失败: %s", e)
        return entries


_BUILTIN_ADAPTERS: tuple[Any, ...] = (BiliBotActivityAdapter(),)


def candidate_names() -> tuple[str, ...]:
    return BUILTIN_CANDIDATE_NAMES


def find_for_plugin(plugin: Any) -> Any | None:
    """为未实现通用协议的外部插件匹配内置只读适配器。"""
    for adapter in _BUILTIN_ADAPTERS:
        try:
            if adapter.matches(plugin):
                return adapter
        except Exception:
            continue
    return None


def _rank_entry(entry: ActivityEntry, now_ts: float) -> float:
    age_h = max(0.0, (now_ts - entry.ts) / 3600.0)
    # 越新鲜得分越高；超过保鲜期前已过滤，这里按 0..12h 平滑衰减
    recency = max(0.0, 1.0 - age_h / max(1.0, ACTIVITY_FRESH_HOURS)) * 3.0
    if entry.ongoing:
        # 正在做且有具体作品名的优先，泛泛的“正在挑选视频”得分压低，让位给刚看完的真实作品
        kind_bonus = 3.6 if entry.title else 0.8
    elif entry.kind in ("watch", "bangumi"):
        kind_bonus = 2.6
    elif entry.kind == "dynamic":
        kind_bonus = 1.9
    elif entry.kind == "comment":
        kind_bonus = 1.4
    else:
        kind_bonus = 1.6

    richness = 0.0
    if entry.summary:
        richness += 0.9
    if entry.mood:
        richness += 0.3
    if entry.score is not None:
        if entry.score >= 8.0:
            richness += 0.9
        elif entry.score <= 4.0:
            richness += 0.6  # 特别踩雷的吐槽点也很自然
    if entry.actions:
        richness += 0.4
    if entry.owner_related:
        richness += 0.8
    return recency + kind_bonus + richness


def select_entries(
    entries: list[ActivityEntry],
    *,
    now_ts: float,
    seen_ids: set[str] | None = None,
    fresh_hours: float = ACTIVITY_FRESH_HOURS,
    sleep_window: tuple[float, float] | None = None,
    limit: int = 2,
) -> list[ActivityEntry]:
    """过滤过期/已聊过/睡眠穿帮项，按鲜活度与可聊性排序并返回前 limit 条。"""
    seen = seen_ids or set()
    fresh_sec = max(60.0, float(fresh_hours) * 3600.0)
    slp_start, slp_end = sleep_window if sleep_window else (0.0, 0.0)

    dedup: dict[str, ActivityEntry] = {}
    for entry in entries or ():
        if not isinstance(entry, ActivityEntry):
            continue
        if not entry.activity_id or entry.activity_id in seen:
            continue
        if not entry.title and not entry.summary:
            continue
        if not entry.ongoing:
            if entry.ts <= 0.0 or entry.ts > now_ts + 300.0:
                continue
            if (now_ts - entry.ts) > fresh_sec:
                continue
            if slp_end > slp_start > 0.0 and slp_start <= entry.ts <= slp_end:
                # 她本应睡着的时段里后台跑出的活动，不拿来当“刚干的事”避免穿帮
                continue
        prev = dedup.get(entry.activity_id)
        if prev is None or len(entry.summary) > len(prev.summary):
            dedup[entry.activity_id] = entry

    ranked = sorted(
        dedup.values(),
        key=lambda e: (_rank_entry(e, now_ts), e.ts),
        reverse=True,
    )
    return ranked[: max(1, int(limit))]


def _fmt_when(entry: ActivityEntry, now_ts: float) -> str:
    if entry.ongoing:
        return "正在进行"
    gap = max(0.0, now_ts - entry.ts)
    if gap < 12 * 60:
        return "刚刚"
    if gap < 60 * 60:
        return f"{int(gap // 60)} 分钟前"
    hours = gap / 3600.0
    if hours < 6.0:
        return f"大约 {int(round(hours))} 小时前"
    return "早些时候"


def build_activity_block(
    entries: list[ActivityEntry],
    *,
    now_ts: float,
    is_group: bool = False,
    adapt_fn: Any = None,
    max_chars: int = ACTIVITY_BLOCK_MAX_CHARS,
) -> str:
    """把选出的 1–2 条外部真实活动排成干净、安全的上下文块。"""
    if not entries:
        return ""
    lines: list[str] = [ACTIVITY_BLOCK_HEADER]
    used_chars = len(ACTIVITY_BLOCK_HEADER) + len(ACTIVITY_BLOCK_FOOTER) + 2

    for entry in entries:
        when = _fmt_when(entry, now_ts)
        src = entry.source or "外部"
        kind_cn = _KIND_CN.get(entry.kind, "近况")
        head = f"- [{when}｜{src}{kind_cn}]"
        bits: list[str] = []
        if entry.title:
            bits.append(f"《{entry.title}》")
        if entry.summary:
            bits.append(entry.summary)
        if entry.mood:
            bits.append(f"当时感觉：{entry.mood}")
        if entry.actions:
            bits.append("还" + "、".join(entry.actions[:2]))
        if entry.owner_related and not is_group:
            note = entry.owner_note or "他之前推荐给你的"
            bits.append(adapt_fn(note) if callable(adapt_fn) else note)
        body = "；".join(b for b in bits if b)
        if not body:
            continue
        row = f"{head} {body}"
        if used_chars + len(row) + 1 > max_chars:
            remain = max_chars - used_chars - 2
            if remain >= 24:
                lines.append(row[:remain].rstrip() + "…")
            break
        lines.append(row)
        used_chars += len(row) + 1

    if len(lines) <= 1:
        return ""
    lines.append(ACTIVITY_BLOCK_FOOTER)
    return "\n".join(lines)


def build_activity_direction(
    entries: list[ActivityEntry],
    *,
    part: str,
    owner_awake: bool,
    is_group: bool = False,
    adapt_fn: Any = None,
) -> str:
    """生成外部近况主动开口方向提示（单次代词适配）。"""
    if not entries:
        return ""
    primary = entries[0]
    src = primary.source or "别处"
    if is_group:
        base = (
            f"现在是{part}。你刚在{src}有过真实活动（见下方记录），"
            "这次在群里随口提起其中最戳你的一件事和大家聊一两句就行——像朋友平时顺嘴分享刚刷到的有趣事或刚追的番。"
        )
    else:
        tail = (
            "他刚说过话、人是醒着的，别提睡觉，直接顺口跟他分享这件事。"
            if owner_awake
            else "顺口跟他提起这件事，别硬套「在干嘛 / 吃饭没」的开场白。"
        )
        base = (
            f"现在是{part}。你刚在{src}有过真实活动（见下方记录），"
            f"这次主动找他，随口聊起其中最戳你的一件事（比如刚刷到/看完的某个点或感想）；{tail}"
        )
    rules = (
        "注意：用自然口语概括内容或只聊最戳你的细节，不要一字不差背完整标题，"
        "不要报评分数字（几分）、不要贴 BV 号或链接、不要像日报一样罗列清单；"
        "只说记录里真实出现过的内容，没写到的情节别自己编。"
    )
    raw = f"{base}\n{rules}"
    return adapt_fn(raw) if callable(adapt_fn) else raw


def check_activity_draft(text: str) -> str:
    """外部近况草稿专属自检：拦 BV 号、链接和“打了 8.5 分”式播报腔。"""
    body = (text or "").strip()
    if not body:
        return ""
    if _BVID_RE.search(body) or _URL_RE.search(body):
        return "外部近况聊起来别直接贴 BV 号或链接，用口语带过就好"
    if _ROBOTIC_SCORE_RE.search(body):
        return "别像播报一样报具体评分数字，直接说自己的感觉就好"
    return ""
