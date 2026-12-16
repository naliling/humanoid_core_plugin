"""插件配置：唯一的默认值来源 + 类型强制 + 范围钳制。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, replace
from typing import Any

from astrbot.api import logger

from .data.cities import DEFAULT_CITY_PLACEHOLDER
from .data.holidays import canonical_date

GRANULARITY_MINUTES: dict[str, int] = {
    "flexible": 0,
    "5min": 5,
    "10min": 10,
    "15min": 15,
    "20min": 20,
    "30min": 30,
    "hourly": 60,
}

# `/拟人 设置` 命令行能直接改的整数项及其合法区间。**只此一份**：`main.py` 的
# `_coerce_setting` 引用它做越界拒绝，`HumanoidConfig.from_raw` 也用它钳制。
# 以前只有 from_raw 有区间，命令行把 `-1` 原样写进配置——回执说「已设为 -1」，
# 实际生效 0（= 不限额度），把闸门整个关掉而用户毫不知情。
INT_SETTING_RANGES: dict[str, tuple[int, int]] = {
    "schedule_min_interval_minutes": (0, 1440),
    "schedule_max_interval_minutes": (0, 1440),
    "llm_idle_silence_minutes": (0, 1440),
    "llm_daily_call_budget": (0, 1_000_000),
}

INJECT_MODES = ("medium", "full", "mood_only")
ENVIRONMENT_MODES = ("both", "private", "group")
CCB_LEAD_MODES = ("auto", "her", "him")
INTIMATE_PACES = ("slow", "normal", "fast", "instant")
CYCLE_STYLES = ("default", "simple")
LAST_INTERACTION_MODES = ("simple", "with_last_msg")

_TRUE_STRINGS = {"1", "true", "yes", "y", "on", "是", "开"}
_FALSE_STRINGS = {"0", "false", "no", "n", "off", "否", "关"}


class _Missing:
    __slots__ = ()

    def __repr__(self) -> str:
        return "<MISSING>"


_MISSING = _Missing()


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in _TRUE_STRINGS:
            return True
        if low in _FALSE_STRINGS:
            return False
    return default


def _as_int(value: Any, default: int, low: int | None = None, high: int | None = None) -> int:
    try:
        out = int(float(value))
    except (TypeError, ValueError):
        out = default
    if low is not None:
        out = max(low, out)
    if high is not None:
        out = min(high, out)
    return out


def _as_float(
    value: Any,
    default: float,
    low: float | None = None,
    high: float | None = None,
) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        out = default
    if out != out:
        out = default
    if low is not None:
        out = max(low, out)
    if high is not None:
        out = min(high, out)
    return out


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _clip_text(key: str, text: str, limit: int) -> str:
    """自由文本项的超长部分会被截断：**必须留一条日志**。

    面板没有 maxLength，用户写进去的东西在解析层被无声砍掉一截，
    面板回显的仍是全文——「配置面板显示的字」与「真正进 prompt 的字」是两份。
    """
    if len(text) <= limit:
        return text
    logger.warning("%s 长度 %d 超过上限 %d：已截断（面板回显的仍是全文）", key, len(text), limit)
    return text[:limit]


def _as_choice(value: Any, options: tuple[str, ...], default: str) -> str:
    """枚举项：认不出来就退回默认值，但**必须留一条日志**。

    以前是纯静默的：面板里写 `"low"`（旧版档位名）、`"GROUP"`（大小写不符）或
    `"1min"`（不在粒度表里），插件照默认值跑，面板显示的还是用户填的那个字。
    用户看到的配置与代码实际用的配置是两份，且没有任何线索。
    """
    text = _as_str(value, default)
    if text in options:
        return text
    logger.warning(
        "配置项取值 %r 不在可选范围内（%s）：已退回默认值 %r",
        value,
        "/".join(options),
        default,
    )
    return default


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value.strip(),) if value.strip() else ()
    if isinstance(value, Iterable):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return ()


def _as_float_tuple(value: Any, default: tuple[float, ...]) -> tuple[float, ...]:
    if not isinstance(value, Iterable) or isinstance(value, (str, bytes)):
        return default
    out: list[float] = []
    for item in value:
        try:
            out.append(float(item))
        except (TypeError, ValueError):
            return default
    return tuple(out) if out else default


def _phase_multipliers(value: Any, default: tuple[float, ...]) -> tuple[float, ...]:
    """周期恢复倍率：按位置对齐到阶段数（8），多退少补。

    老版本是 6 段（v2.14 之前），阶段数已改成 8 段。以前长度对不上就**整表**
    退回默认：用户填了 4 个倍率，前 4 档明明有明确含义，却一个都不生效，而面板
    回显的仍是他填的那 4 个数。现在按位置取前 N 项，缺的用默认补，多的丢掉并喊一声。
    """
    out = _as_float_tuple(value, default)
    if len(out) == len(default):
        return out
    if not out:
        return default
    logger.warning(
        "energy_recovery_phase_multipliers 需要 %d 个数，收到 %d 个："
        "已按位置对齐（前 %d 项生效，其余用默认值）",
        len(default),
        len(out),
        min(len(out), len(default)),
    )
    aligned = list(out[: len(default)])
    aligned.extend(default[len(aligned):])
    return tuple(aligned)


def _date_entry(item: Any) -> dict[str, str] | None:
    """把日期列表里的一项解析成 `{"date": …, "name": …}`；认不出来返回 None。

    两种形态都收：Mapping（带 `templates` 的列表编辑器产出的正常形状），
    以及**纯字符串**——面板的 list 编辑器在没有 `templates` 时产出的就是一串字符串，
    而 `holidays` 的 hint 一直教用户「日期写 MM-DD」，所以这是真实可达的输入。
    字符串支持 `05-20`、`2026-05-20`，日期后面可以用空格或冒号跟一个名称。
    """
    if isinstance(item, Mapping):
        raw_date = item.get("date", "")
        name = str(item.get("name", "") or "").strip()
    else:
        text = str(item or "").strip()
        if not text:
            return None
        head, sep, tail = text.partition(":")
        if not sep:
            parts = head.split(None, 1)
            head = parts[0] if parts else ""
            tail = parts[1] if len(parts) > 1 else ""
        raw_date, name = head, tail.strip()
    full, month_day = canonical_date(raw_date)
    if not (full or month_day):
        return None
    # 存归一化后的写法：`6-1` → `06-01`，下游 resolve_holiday 再用一次 canonical 也不会走样。
    return {"date": full or month_day, "name": name}


def _as_mapping_tuple(value: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, Iterable) or isinstance(value, (str, bytes)):
        return ()
    out: list[dict[str, Any]] = []
    for item in value:
        entry = _date_entry(item)
        if entry is None:
            if item not in ("", None):
                # 原来是**静默丢弃**：用户按 hint 填了日期却完全不生效，日志里一个字都没有。
                logger.warning("日期列表项无法解析，已忽略：%r", item)
            continue
        out.append(entry)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class HumanoidConfig:
    max_energy: float = 100.0
    enable_cycle: bool = True
    cycle_length: int = 28
    energy_decay_rate: float = 0.5
    cycle_description_style: str = "default"
    enable_energy_natural_recovery: bool = True
    energy_natural_recovery_per_minute: float = 0.15
    energy_natural_recovery_interval_minutes: int = 1
    energy_consumption_per_msg: float = 0.04
    energy_recovery_phase_multipliers: tuple[float, ...] = (
        0.5, 1.0, 1.6, 1.9, 2.0, 1.1, 0.9, 0.7
    )

    use_llm_schedule: bool = True
    schedule_provider_name: str = ""
    schedule_fallback_provider_name: str = ""
    schedule_allow_global_fallback: bool = True
    schedule_retry_interval_seconds: int = 2
    schedule_llm_timeout_seconds: int = 60
    schedule_generation_max_attempts: int = 2
    schedule_max_slots: int = 96
    # 兼容旧配置：字段与解析保留，当前版本不使用此间隔。
    schedule_refresh_minutes: int = 15
    # 兼容旧配置：字段与解析保留；当前版本不按此概率提前重排。
    schedule_change_chance: int = 30
    schedule_provider_cooldown_minutes: int = 30
    # 日程两次调模型之间的间隔（分钟）：每次生成后在这个区间里**随机**抽一个
    # 「下次最早可再排」的时间。随机是为了让节奏像「随机发生的事」，而不是固定
    # 周期的计时器（这是拟人插件，不该按表打卡）。两项相等 = 固定间隔。
    schedule_min_interval_minutes: int = 30
    schedule_max_interval_minutes: int = 60
    # 多久没人发消息就停掉后台的模型调用（分钟）。没人看着时，背景日程不值得
    # 每次都去问模型；用户一说话立刻恢复。0 = 不静默。
    llm_idle_silence_minutes: int = 60
    # 每日调用预算（次）：所有 bot 共享一个自然日计数，防止多开几个 bot 撞穿额度。
    # 情绪分析不计入。0 = 不限。
    # 默认 500（v3.1.35，原来是 200）：线上实测 6 个角色下 200 次一天，情绪分析
    # 吃掉 149 次，日程只剩 51 次——平均每个角色一天 8 次，整段日程基本只能靠兜底。
    llm_daily_call_budget: int = 500
    # 均衡参考偏好：会作为「仅供参考」的偏好递给模型，与人设和身体状态一起权衡，
    # 不是必须服从的指令。
    # ↓ 面板最后一项。默认关。
    ccb: bool = False
    schedule_prompt_extra: str = "劳逸结合，有动有静，节奏均衡。"
    # 生成日程时人设最多注入多少字。
    #
    # 原来写死 1200。人设里写着外貌、物种、年纪、偏好——这些正是决定日程长什么样的
    # 东西，写得越细越容易被砍掉尾巴，于是模型只看到「会说话的小马」，看不到
    # 「18 岁、有主见、喜欢夜里出去」，排出来的东西退回通用模板。
    #
    # 调大会让请求变大（日程一天跑 1~2 次），所以留成配置项而不是无限放开；
    # 人设再长也只到这里，超出部分照常按行边界截断。
    schedule_persona_max_chars: int = 3000
    # 自由文本配置项，必须卡长度：它逐字进入日程生成 prompt，有人能往里面粘一整篇设定。
    SCHEDULE_PROMPT_EXTRA_MAX = 300
    schedule_time_granularity: str = "flexible"
    # 日程直接按 AstrBot 当前生效的人格设定生成（v2.15 起）。关掉后 prompt 里不带入设，
    # 回到中性身份；schedule_prompt_extra 两种情况下都照带。
    schedule_use_persona: bool = True
    # v4.4.0 自由日程：不再用 invented 硬拒 / needless_sleep 硬闸 / 本地空档补位；
    # 默认开。关掉退回旧的严格日程闸门。
    schedule_free_planning: bool = True

    admin_qq: tuple[str, ...] = ()
    # 预置角色 QQ（issue #11 第 4 条）：这些号没发过消息也给她开一份身份档案，
    # 逗号/空白分隔。**只多一份档案**，不代表本插件能驱动另一台机器上的 bot。
    preset_role_ids: str = ""

    weather_enabled: bool = True
    weather_api_key: str = ""
    # 留空时直接用 timezone_city（需为 OpenWeather 能识别的英文名+国家码，如 Beijing,CN）。
    # v2.13.2 默认写死 Heyuan,CN，于是「她在北京」但「她那边天气是河源」，两个城市对不上。
    weather_location: str = ""
    weather_refresh_minutes: int = 60
    # 出网代理（issue #11）。AstrBot 自己不吃系统代理，api.openweathermap.org 在国内
    # 直连常年 getaddrinfo failed / TimeoutError；这里填了就由 `_fetch_json` 带上 proxy。
    weather_proxy: str = ""

    # 输入状态（正在输入）。
    #
    # 回复期间向 QQ 报「正在输入」，做法照市场插件 astrbot_plugin_input_state_by_nc：
    # 只在 NapCat（aiocqhttp）私聊里生效，其他平台/群聊自动跳过。
    # QQ 的输入状态约 8~10 秒自己会消失，所以要按 interval 高频重报；
    # timeout 是兜底：万一响应钩子没回来，别让「正在输入」一直闪下去。
    input_state_enabled: bool = True
    input_state_interval_seconds: float = 0.5
    input_state_timeout_seconds: float = 120.0
    # 「正在输入」上报节流（v3.0.0，P2-12）：单条 20 秒回复按 0.1 秒上报就是 200 次
    # call_action，NapCat/QQ 侧有风控风险。最小间隔管「两次上报之间至少隔多久」，
    # 最大帧数管「一条回复最多报多少帧」——两个闸都只减少上报，不影响视觉连续。
    input_state_min_interval_seconds: float = 0.3
    input_state_max_frames: int = 60

    inject_activity_context: str = "medium"

    # 叙事心理层的四个剂量旋钮（v3.1.53）：以前硬编码在 psyche.py、不进配置，
    # 用户想让「她多惦记、多开口」都改不了。现在面板可调，默认值保持原来的克制。
    psyche_rumination_threshold: float = 0.55  # 心事浮上来的显著性门槛
    psyche_inject_max_lines: int = 2           # 一次最多注入几句心理话
    psyche_min_interval_seconds: float = 180.0  # 后台写心理记录的节流
    psyche_daily_cap: int = 40                 # 每天最多写几条心理记录

    # ── 个人主体层（v3.1.66）：她自己是谁 / 想做什么 / 经历过什么 ──
    # 为什么这些不是 psyche 的字段：psyche 是**用户级**的心里账（她跟这个人之间），
    # 主体层是**角色级**的（换谁跟她聊，她还是她）。两者存储位置都不同。
    self_model_enabled: bool = True
    # 注入剂量：每条消息最多 1 行自我认知 + 1 行目标（用户 2026-12-04 明确指定）。
    # 0 = 这一类不注入（面板照常可看），不是「关掉整个主体层」。
    self_inject_self_lines: int = 1
    self_inject_goal_lines: int = 1
    # 反思节奏：默认 30 分钟一次、每天最多 6 次。比 psyche（180 秒 / 40 次）慢得多，
    # 因为「她是个什么样的人」本来就该慢慢变；一天聊天不该改写人格（验收 5）。
    self_reflect_interval_seconds: float = 1800.0
    self_reflect_daily_cap: int = 6
    # 候选 → 稳定的门槛：≥3 条独立证据、跨 ≥3 天。低于门槛的只留在面板里。
    self_promote_min_evidence: int = 3
    self_promote_min_days: float = 3.0
    goals_max_active: int = 5
    experience_max_lines: int = 4000
    # 固定上下文段（她眼里的自己 / 正在推进的事 / 最近经历的）：每段 ≤200 token、
    # 三段合计 ≤600 token。关掉 = 三段全不注入，提示词与加这三段之前**逐字一致**
    # （老配置文件里没有这个键 → 读出来是默认 True，不需要迁移）。
    prompt_blocks_enabled: bool = True
    decisions_max_items: int = 120
    # 注入的 Token 硬预算：超了按显著度从低到高丢句，必需品（时间/称呼/场景）永不丢。
    inject_token_budget: int = 3500
    environment_mode: str = "both"
    enable_chat_awareness: bool = True
    show_city_time_in_low_intrusion: bool = True
    timezone_city: str = DEFAULT_CITY_PLACEHOLDER

    # 穿搭（humanoid/outfit.py）：给她一件贴身的衣服。
    # 手写预设（outfit_preset / 按角色覆盖）优先；没有就按识别到的物种取内置默认；
    # 两者都没有（判不出她是什么）→ **什么都不注入**（宁缺勿错）。
    outfit_enabled: bool = True
    outfit_preset: str = ""
    # 要不要按场景调（睡觉→睡衣、洗澡→不穿、出门冷天→加外套、生理期/不适→宽松）
    outfit_scene_variation: bool = True

    mood_enabled: bool = True
    mood_provider_name: str = ""
    mood_sensitivity: int = 60
    mood_decay_hours: float = 6.0
    # 为什么改默认（3.1.0）：35 落在 ccb_affection_min（50）之下 15 分，新用户
    # 起步就够不到「想更进一步」的门槛，报告 P1-5 说的「默认值互相矛盾」就是这一处。
    # 55 比 50 高 5 分，delta_cap=2 时三条消息就能越过门槛，既够得到又不会一上来就满。
    mood_initial_affection: int = 55
    # 4.2.0：亲近欲从「五道参数全中」改成连续状态——能不能开始只看亲近欲这一条，
    # 好感不再参与准入，只决定走到哪一档、她多主动。libido_rise / affection_rise
    # 两个旧门槛保留字段（旧配置还能读），但已不参与判定；默认归零免得误导。
    ccb_libido_min: float = 30.0
    ccb_libido_rise: float = 0.0
    ccb_affection_min: float = 50.0
    ccb_affection_rise: float = 8.0
    ccb_affection_deep: float = 75.0
    # P1：她的身体唤醒（soma.arousal）参与「她有多想」。
    # 关掉**只去掉身体那一项**（等价于恒按 arousal=50 算），主动度里另外三项
    # （亲近欲涨幅 / 有没有在生气 / 关系档位）照常参与——这一点别写成
    # 「关掉 = 回到旧版」，第四档仍然可能开。
    ccb_use_arousal: bool = True
    # P1：允许她主动开口（社交层按 `CoreFacade.intimacy()` 派由头）。
    # 默认关：没装 autonomous_social 的部署不该因为升级多出一个出口。
    ccb_proactive: bool = False
    # (C 数据层）：**静态**身体档案。初始化一次就固定，之后改面板不会动
    # 已经定下的值——用户明确要的「不管多久以后」。
    #
    # 深度上限是**阈值**，不是"此刻有多深"：每轮只被比较一次，不参与计算。
    # 他的长度是**每个用户各一份**，这里给的是第一次的初值。
    ccb_body_depth_cap_cm: float = 14.0
    ccb_body_sensitivity: int = 60
    # 必须大于 ccb_body_depth_cap_cm（默认 14），否则「过深」这一档在出厂配置下
    # 永远触发不到：13 <= 14，判定过深的那个比较恒假。
    ccb_partner_length_cm: float = 15.0
    # (B 表现层）：场景内要不要多给那段姿势/位置/深度/阶段。
    # 关掉就退回纯单行注入，与 2.28.6 完全一致。
    ccb_scene_detail: bool = True
    # 每轮都把「她欲望在什么位置 / 在不在亲密场景里 / 余韵还剩多久」写进上下文。
    # 关掉就回到旧版：只有真的触发时才有那一句（模型看不到"有点想但还没到"）。
    ccb_presence: bool = True
    # v3.1.66：CCB 的准入由她自己那一侧（SelfModel.private_life）接管。
    # 关掉 = 回到 3.1.65 的固定数值门槛（好感 50 / 欲望 38 那种），行为与旧版一致。
    ccb_use_self_model: bool = True
    # 她的意愿下限：readiness 低于这个数就是「这会儿没那个心思」。
    # 这是她自己那侧的尺度，不是好感门——同一个好感，她今天想不想由今天的状态决定。
    ccb_self_model_floor: float = 0.30
    # 面板手动指定物种/身体结构（如「小马宝莉」「半人马+触手」）。
    # 空 = 自动按人设识别；人设没写清楚时才需要填。
    ccb_species: str = ""
    # 面板手动指定**身体类型**（v3.1.38）：human / hoof / paw / scale。
    # 空 = 由物种自动推断。填了就压过自动判定——「她是兽人，但有手」这种靠词表
    # 猜不准的，用户自己一句话就定了，比继续扩词表可靠。
    ccb_body: str = ""
    # 这一场她想不想主导：auto（按人设+动作比例）/ her（强制主动措辞）/ him（被动）。
    # 只改注入措辞，不强制模型行为——写清楚，免得用户以为拨了就一定主动。
    ccb_lead: str = "auto"
    # (D）：到顶之后的余韵窗（分钟）。0 = 到顶就什么都不剩。
    ccb_aftercare_minutes: int = 120
    # 
    # 谁说的 / 命中哪个词 / 判成什么 / 原文前 40 字。
    # 这是"判断好不好"唯一能验证的办法——不打开就不知道命中率有多低。
    ccb_scene_log_debug: bool = False
    # 。0 = 不回落。
    #
    # 不回落的话，亲近欲（ccb 的主门槛）只涨不退，等于每做一次都给下一次续火。
    # 只动 libido，不动好感——好感是长线评价，不该被一次性事件拉下来。
    ccb_refractory_libido: float = 12.0
    # 亲密功能只对这些 QQ 开放（空 = 不设限，与旧行为一致；写 "*" 也等于不设限）。
    # 好感门槛只回答「关系够不够近」，不回答「这个人该不该看到这一段」；
    # 名单补的是后者：朋友养到 50 好感就自动解锁，还得在状态页看见亲近欲和
    # 差值，是件很难解释的事。
    ccb_allowed_users: tuple[str, ...] = ()

    # ── 场内亲密推进（源自 astrbot_plugin_fish_heart v0.5.8，MIT, © 2026 LLL / Vivy33）──
    #
    # 与 ccb 的分工：ccb 判「能不能、允不允许、到哪一档」，这一层判「场上现在多热、
    # 谁先到、还有多少力气、哪几处是软肋」。默认关：它必须 ccb 同时开着才有意义
    # （桥接层第一道闸就是 ccb 的同意状态），单独打开什么都不会发生。
    intimate_enabled: bool = False
    # 场内节奏：slow 慢热 / normal 适中 / fast 偏快 / instant 一触即达。
    intimate_pace: str = "normal"
    # 亲密偏好池：23 项（13 触碰 / 10 语气），按人自动抽定 2+2。
    # 关掉 = 只有兴奋度与体力，没有软肋层。
    intimate_traits_enabled: bool = True
    # 人格级偏好指定（如「触碰:耳垂,锁骨；语气:撒娇」）。空 = 自动抽定。
    intimate_traits_spec: str = ""
    # 是否允许选 instant 档。关掉时配置填了 instant 也按 normal 走：
    # 那一档的体验强度与其它三档不在同一量级，值得一个单独的确认动作。
    intimate_pace_instant: bool = False
    # ── 认主（源自 astrbot_plugin_master_aware v4.6.0，MIT, © 2026 大肥鱼）──
    #
    # 模型看不到发送者 QQ，人设里写「主人是 xxx」只让它知道存在一个主人，
    # 不知道眼前这个人是不是。这一层在每轮请求里补上那句是非题。默认关：
    # 开着但名单为空时同样不生效（名单是它唯一的输入）。
    master_enabled: bool = False
    # 主人 ID 名单（纯数字）。多平台用自己的平台 ID：填不对等于没填，
    # 这也是为什么非数字一律被丢弃而不是「尽力匹配」。
    master_qq: tuple = ()
    # 对主人的称呼。「主人」之外常用「爸爸」「头儿」——改这里，防冒充与
    # 被问判定按同一个称呼走，不需要改关键词表。
    master_title: str = "主人"
    # 除名单外的人自称主人不算数。
    master_impersonation_guard: bool = True
    # 非主人自称主人时注入纠正。
    master_deny_claim: bool = True
    # 被问「你是谁的主人 / 我是谁」时如实回答。
    master_answer_question: bool = True
    # 主人记忆：把关于主人的事存进状态，每轮按关键词最多贴 1 条。
    master_memory_enable: bool = True
    # 称呼轮换：`master_alias_pool` 里按认识天数轮着来；关掉就一直用 title。
    master_alias_enable: bool = False
    master_alias_pool: tuple = ()
    # 久别重逢：隔 N 天没说话，可以自然提一句。
    master_absence_enable: bool = True
    master_absence_days: int = 3
    # 认主纪念日（第 100 / 365 / 730 / 1000 天）。
    master_anniversary_enable: bool = True
    # 暗号：对不同的人用不同语气，默认关。
    master_password_enable: bool = False
    master_password_word: str = ""
    master_password_note: str = ""
    # 护短：有人 @ 主人且语气不客气时按概率护一句，带冷却。默认关。
    master_defend_enable: bool = False
    master_defend_probability: float = 0.1
    master_defend_cooldown_minutes: int = 30
    master_defend_note: str = ""
    # 群里被问「主人是谁 / 我是谁」时，在回复末尾 @ 主人（不依赖模型输出）。
    master_mention_in_group: bool = True
    mood_initial_libido: int = 34
    mood_initial_aggression: int = 28
    mood_affection_override: tuple[str, ...] = ()
    mood_affection_delta_cap: int = 2
    # v2.27.8：一句孤立的难听话只动心情不动好感，连着说才扣（A12）。
    mood_negative_streak_required: int = 2
    # v2.27.8：底部减速 + 情绪韧性（A7/A11）。
    mood_negative_softening: bool = True
    # v2.27.8：恢复侧——道歉回温 + 低于基线时暖话加成 + 连着哄加速消气（B1/B2/B3）。
    mood_recovery_bonus: bool = True
    # v2.27.8：冷静期（D）——好感跌破门槛后她带情绪冷着，并在这段时间里不主动找 TA。
    cooling_enabled: bool = True
    cooling_affection: int = 10
    cooling_minutes: int = 15
    cooling_no_proactive_days: int = 3
    mood_log_enabled: bool = True
    mood_log_max_entries: int = 28
    # 这三个是 **float**（原为 int）：触发口径是「同一自然日累计幅度」，
    # 内置上限分别是 0.6 / 0.5 / 0.8（见 mood.py 的 LOG_THRESHOLD_*），
    # 生效阈值 = min(面板值, 内置上限)。面板只能调得**更敏感**（更频繁记录）：
    # 调大没用，因为日累计本来也够不到大阈值——那正是 v2.27.26 之前
    # 「跑了 4 天 mood_logs 一条都没有」那个 P0 的成因。
    # **不要**改回 int：0.6 会被 int() 截成 0，面板显示的与实际生效的对不上。
    mood_log_threshold_affection: float = 0.6
    mood_log_threshold_libido: float = 0.5
    mood_log_threshold_aggression: float = 0.8
    mood_update_timeout: float = 120.0
    mood_tag_enabled: bool = True
    mood_use_llm_for_delta: bool = True
    mood_provider_cooldown_minutes: int = 5
    # 为什么改默认（3.1.0）：10 条才送一次分析，配合 delta_cap=2 时，一段十几条的
    # 对话里情绪只更新一两次，用户感觉「她根本没反应」。4 条一次，单轮成本可控。
    mood_llm_interval_messages: int = 4
    # 群聊单独一个更宽的间隔（3.1.15）。群消息占全部入站消息的九成以上，和私聊
    # 共用同一个间隔的话，光是群里别人聊天就会把分析调用翻十倍。群聊只跟踪
    # 已经有档案的熟人（`core_instance._mood_tracks`），间隔放宽到 20。
    mood_group_llm_interval_messages: int = 20
    # 攒到间隔就触发时，一次最多把这么多条合起来分析（旧的在前）
    mood_llm_batch_max: int = 10
    # 每条截多少字进分析（10 条加起来仍可控）
    mood_llm_message_chars: int = 300
    mood_enabled_in_group: bool = False
    mood_data_retention_days: int = 30
    # 整条用户记录的静默期（天）：只剩称呼/初遇时间这种「没有可清理内容」的条目，
    # 不活跃超过这么久就**整条删掉**。原来写死 90 天（`mood.STALE_USER_RETENTION_DAYS`，
    # 代码注释里就写着「配置项由主会话另行添加」）——一个 bot 攒到 7000+ 用户、
    # state.json 2.5 MB，就是这个数字撑出来的。
    #
    # v3.0.0 语义修正（P2-09）：**0 = 永不按静默期删除整条用户记录**（以前 0 会退回
    # 常量 90 天，用户设 0 反而更早丢称呼/初遇，与注释完全相反）。>0 时只删「仅剩
    # 称呼/初遇这类没有可清理字段」的条目；纯空壳 `{}` 条目不承载任何用户数据，
    # 仍会被清掉（这是 0 的唯一例外，属存储清理，见 mood.py 的实现注释）。
    stale_user_retention_days: int = 30
    # 自动认定称呼：用户还没设过称呼时，从消息带的名字（群聊优先群名片）认一次怎么叫 TA。
    # 只填空白、门槛很严、认过之后永不改动——用户 /叫我 设的更不会被它碰。
    auto_nickname: bool = True
    # 自动识别用户：开着就把**这条消息的发送者名**（群名片 / QQ 昵称）取来当对方的标识，
    # 注入里用真名区分「她」和「你」；关着统一写「TA」。默认关。
    auto_identify_user: bool = False

    social_energy_enabled: bool = True
    # 社交能量：这两个数**必须和群里的实际消息量对得上**，否则整个机制等于不存在。
    #
    # 当前默认 0.1/条 + 3.0/分钟（=180/小时）。按 4 个号每天共约 1 万条估算，
    # 每号约 104 条/小时，消耗约 10.4/小时，远低于恢复；social_energy 会长期接近满值，
    # behavior.py 的低精力分支因此很难触发，不能视作已验证有效的疲劳机制。
    #
    # 校准方法：把「每条扣多少 × 每小时消息数」和「每分钟回血 × 60」放一起看——
    # 只有消耗速率**大于**回血速率，她才会真的累下去。0.5/条 + 1.0/分钟下，
    # 一小时 140 条 ≈ 扣 70、回 60，净掉 10；安静下来约 100 分钟回满.
    social_energy_consumption_per_msg: float = 0.1
    social_energy_recovery_per_minute: float = 3.0
    social_energy_reset_hour: int = 0
    social_energy_recovery_interval_seconds: int = 60

    # 过程（services/process.py）：她手上这件事本身会走完、会换阶段。
    # 这三个键以前**不存在**，而 process.py 直接读 `cfg.process_min_duration` 等——
    # 它一被实例化起来就是 `AttributeError`。之所以一直没炸，是因为那个服务在全项目里
    # 零实例化（v2.27.27 才接线）。
    process_min_duration: int = 20
    process_max_duration: int = 180
    process_history_limit: int = 20

    night_mode_enabled: bool = True
    night_start_hour: int = 23
    night_end_hour: int = 6
    # 上下文里要不要写「这会儿在她的睡眠时段/最该睡的时候」这条事实。
    # 旧名 night_mode_force_sleep 的语义是「睡着时把状态说得多硬」——那已经是替她决定
    # 怎么开口了。现在只有给不给这条事实两种选择，给什么都是同一句身体描述。
    show_sleep_window: bool = True
    night_deep_sleep_ratio: float = 0.5

    debug_mode: bool = False
    holidays: tuple[dict[str, Any], ...] = ()
    state_flush_interval_seconds: int = 60
    last_interaction_threshold_minutes: int = 1
    last_interaction_mode: str = "with_last_msg"
    # 兄弟 bot 互聊护栏（humanoid/sibling_chat.py）：同一对角色在窗口内最多连续放行
    # N 次。以前这两个值是硬编码 600 秒 / 3 次，部署里改不了。
    sibling_window_seconds: float = 600.0
    sibling_max_turns: int = 3

    # v2.14 生理层（soma）
    soma_enabled: bool = True
    body_tick_seconds: int = 60
    sleep_need_hours: float = 8.0
    # v3.1.0：睡眠自锁的硬上限（小时），0 = 自动取 max(10, sleep_need_hours + 3)。
    # 日程一旦回落成「只有一段睡」的模板，`asleep_since` 就再没人清：出了那段就是
    # 日程空窗（unknown），`_integrate` 的 unknown 分支既不记睡也不记醒，于是她
    # 永久「在睡」——注入里说她睡着、social 闸门每轮都把她挡掉。这个上限是最后
    # 一道保险：睡过它一律结算成醒，不再等日程。
    max_sleep_hours: float = 0.0
    meal_interval_hours: float = 4.5
    sitting_discomfort_minutes: int = 90
    desire_refill_hours: float = 12.0
    weather_affects_body: bool = True
    contract_enabled: bool = True

    # v2.14.2：让「她几点起」只由夜间窗口一处决定
    schedule_follow_night_window: bool = False

    # ── v2.28.9：日程的「保鲜期 / 打断 / 续做」 ──────────────────────
    #
    # 用户原话：「日程生成还是有限制，所谓的保鲜期，就不是可以中途打断换一个，
    # 或在当前日程接下去的。我需要加，加逻辑与功能」。
    # 这几道闸原来全是 schedule.py 里写死的秒数（INTERRUPT_TTL_SECONDS 等），
    # 面板上改不了；现在每一项都可配，常量只留作默认值来源。
    #
    # - 来访保鲜期：有人来找过她这件事，超过这么久没被用上就不算数；
    # - 事件保鲜期：被夸/被骂这类「刚刚的事」，隔久了就不该再影响这一段；
    # - 日程继续：`/拟人 日程继续` 一次把当前段延长多少分钟；
    # - 挂起保鲜期：被打断的那件事保留多久，期间可以回去接着做；
    # - 安静间隔：两条私聊之间至少隔这么久才算「打破安静」；0 = 任何一条都算；
    # - 打断冷却：两次「算作来访」之间至少隔这么久；
    # - 叫住她就打断：私聊里出现「在吗/你在干嘛/陪我」这类明确叫住她的话时，
    #   即使没熬过安静间隔也算一次来访（仍受冷却；群聊永远不算）。
    schedule_interrupt_ttl_minutes: int = 60
    schedule_event_ttl_minutes: int = 30
    schedule_continue_minutes: int = 45
    schedule_pause_ttl_minutes: int = 180
    schedule_interrupt_quiet_minutes: int = 45
    schedule_interrupt_cooldown_minutes: int = 60
    schedule_interrupt_on_call: bool = True

    # v3.1.4：收尾沉默守卫（见 humanoid/closing.py）。她已经在窗口内用「晚安」这类话
    # 收过尾、对方也只回了句「晚安」时，不再补一条同义道别——线上复现过一整屏「晚安」
    # 来回。关掉退回旧行为：用户道晚安，她照答。
    closing_guard_enabled: bool = True
    closing_guard_window_seconds: int = 1800
    # 每轮给模型的短提示（「上一轮你已经道过晚安」）。关掉只保留静默判定。
    closing_guard_prompt_enabled: bool = True

    # v3.1.5：注入侧证据卡（见 humanoid/opportunity.py、main.py 的 _evidence_note）。
    # 为什么加：以前上下文里只有「此刻的她」和身体事实，没有**具体可提的事**，模型
    # 主动开口时只能编。开：每轮把 core 侧算好的卡连同出处与剩余有效期递进去；关：
    # 这一块完全不出现，上下文回到 v3.1.4 的样子。
    opportunity_evidence_enabled: bool = True

    # v3.1.6：问候机会（见 humanoid/anchors.greeting_opportunities）。为什么加：问候窗口
    # 原来只活在推理层——模型知道「现在适合开口」，却拿不到一条可指认的由头，于是开口
    # 只能空泛地问「在干嘛」。开：把窗口翻成 kind=greeting 的卡并进证据卡块（source 写
    # 「问候时机」）；关：问候卡不出现，证据卡回到 v3.1.5 的样子。
    greeting_opportunity_enabled: bool = True

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any] | None) -> HumanoidConfig:
        src: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}

        def pick(key: str) -> Any:
            return src.get(key, _MISSING)

        d = cls()

        def b(key: str) -> bool:
            v = pick(key)
            return getattr(d, key) if v is _MISSING else _as_bool(v, getattr(d, key))

        def i(key: str, low: int | None = None, high: int | None = None) -> int:
            v = pick(key)
            return getattr(d, key) if v is _MISSING else _as_int(v, getattr(d, key), low, high)

        def f(key: str, low: float | None = None, high: float | None = None) -> float:
            v = pick(key)
            return getattr(d, key) if v is _MISSING else _as_float(v, getattr(d, key), low, high)

        def f_warn(key: str, low: float, high: float) -> float:
            """数值项越界/读不出时按边界或默认值生效，但**必须留一条日志**。

            这些项的 schema 曾没有 minimum/maximum：面板放行任意值并原样回显，
            代码却用 max()/min() 静默夹住——用户看到的是自己填的数，生效的是边界值。
            """
            v = pick(key)
            default = getattr(d, key)
            if v is _MISSING:
                return default
            try:
                out = float(v)
            except (TypeError, ValueError):
                logger.warning("%s=%r 无法解析为数值：用默认值 %g", key, v, default)
                return default
            if out != out:
                logger.warning("%s=%r 不是有限数：用默认值 %g", key, v, default)
                return default
            if not (low <= out <= high):
                logger.warning("%s=%r 超出 [%g, %g]：按边界值生效", key, out, low, high)
                out = min(max(out, low), high)
            return out

        def s(key: str) -> str:
            v = pick(key)
            return getattr(d, key) if v is _MISSING else _as_str(v, getattr(d, key))

        def c(key: str, options: tuple[str, ...]) -> str:
            v = pick(key)
            return getattr(d, key) if v is _MISSING else _as_choice(v, options, getattr(d, key))

        def s_opt(key: str) -> str:
            v = pick(key)
            return getattr(d, key) if v is _MISSING else ("" if v is None else str(v).strip())

        cfg = cls(
            max_energy=f_warn("max_energy", 1.0, 10_000.0),
            enable_cycle=b("enable_cycle"),
            cycle_length=i("cycle_length", 1, 365),
            # 面板 v3.0.2 起是数值项（旧存档里是 4 档字符串，float() 照样能读）。
            energy_decay_rate=f_warn("energy_decay_rate", 0.0, 3.0),
            cycle_description_style=c("cycle_description_style", CYCLE_STYLES),
            enable_energy_natural_recovery=b("enable_energy_natural_recovery"),
            energy_natural_recovery_per_minute=f("energy_natural_recovery_per_minute", 0.0, 0.9),
            energy_natural_recovery_interval_minutes=i("energy_natural_recovery_interval_minutes", 1, 1440),
            energy_consumption_per_msg=f("energy_consumption_per_msg", 0.0, 0.9),
            energy_recovery_phase_multipliers=_phase_multipliers(
                pick("energy_recovery_phase_multipliers"), d.energy_recovery_phase_multipliers
            ),
            use_llm_schedule=b("use_llm_schedule"),
            schedule_provider_name=s_opt("schedule_provider_name"),
            schedule_fallback_provider_name=s_opt("schedule_fallback_provider_name"),
            schedule_allow_global_fallback=b("schedule_allow_global_fallback"),
            schedule_retry_interval_seconds=i("schedule_retry_interval_seconds", 0, 600),
            schedule_llm_timeout_seconds=i("schedule_llm_timeout_seconds", 10, 300),
            schedule_generation_max_attempts=i("schedule_generation_max_attempts", 1, 5),
            schedule_max_slots=i("schedule_max_slots", 6, 96),
            schedule_refresh_minutes=i("schedule_refresh_minutes", 1, 1440),
            schedule_change_chance=i("schedule_change_chance", 0, 100),
            schedule_provider_cooldown_minutes=i("schedule_provider_cooldown_minutes", 0, 1440),
            # 这四项的区间只在 INT_SETTING_RANGES 里写一次：命令行写回（main.py）
            # 与这里的钳制必须用同一份，否则「回执说 -1、实际 0」那类事会再来。
            schedule_min_interval_minutes=i(
                "schedule_min_interval_minutes", *INT_SETTING_RANGES["schedule_min_interval_minutes"]
            ),
            schedule_max_interval_minutes=i(
                "schedule_max_interval_minutes", *INT_SETTING_RANGES["schedule_max_interval_minutes"]
            ),
            llm_idle_silence_minutes=i(
                "llm_idle_silence_minutes", *INT_SETTING_RANGES["llm_idle_silence_minutes"]
            ),
            llm_daily_call_budget=i(
                "llm_daily_call_budget", *INT_SETTING_RANGES["llm_daily_call_budget"]
            ),
            schedule_prompt_extra=_clip_text(
                "schedule_prompt_extra",
                s_opt("schedule_prompt_extra"),
                cls.SCHEDULE_PROMPT_EXTRA_MAX,
            ),
            schedule_time_granularity=c("schedule_time_granularity", tuple(GRANULARITY_MINUTES)),
            schedule_use_persona=b("schedule_use_persona"),
            schedule_free_planning=b("schedule_free_planning"),
            admin_qq=_as_str_tuple(pick("admin_qq")),
            preset_role_ids=s_opt("preset_role_ids"),
            weather_enabled=b("weather_enabled"),
            weather_api_key=s_opt("weather_api_key"),
            weather_location=s_opt("weather_location"),
            weather_refresh_minutes=i("weather_refresh_minutes", 1, 1440),
            weather_proxy=s_opt("weather_proxy"),
            input_state_enabled=b("input_state_enabled"),
            input_state_interval_seconds=f("input_state_interval_seconds", 0.1, 10.0),
            input_state_timeout_seconds=f("input_state_timeout_seconds", 10.0, 600.0),
            input_state_min_interval_seconds=f("input_state_min_interval_seconds", 0.1, 10.0),
            input_state_max_frames=i("input_state_max_frames", 5, 500),
            inject_activity_context=c("inject_activity_context", INJECT_MODES),

            psyche_rumination_threshold=f("psyche_rumination_threshold", 0.0, 1.0),
            psyche_inject_max_lines=i("psyche_inject_max_lines", 1, 10),
            psyche_min_interval_seconds=f("psyche_min_interval_seconds", 0.0, 86400.0),
            psyche_daily_cap=i("psyche_daily_cap", 0, 1000),
            self_model_enabled=b("self_model_enabled"),
            self_inject_self_lines=i("self_inject_self_lines", 0, 3),
            self_inject_goal_lines=i("self_inject_goal_lines", 0, 3),
            self_reflect_interval_seconds=f("self_reflect_interval_seconds", 60.0, 86400.0),
            self_reflect_daily_cap=i("self_reflect_daily_cap", 0, 100),
            self_promote_min_evidence=i("self_promote_min_evidence", 1, 10),
            self_promote_min_days=f("self_promote_min_days", 0.0, 90.0),
            goals_max_active=i("goals_max_active", 1, 20),
            experience_max_lines=i("experience_max_lines", 100, 200000),
            prompt_blocks_enabled=b("prompt_blocks_enabled"),
            decisions_max_items=i("decisions_max_items", 20, 500),
            # 这一项曾经是 113 个字段里唯一不走 i()/f() 的（直接 int(src.get(...))），
            # 面板里填个 'abc' 或 '3000.0' 就会抛 ValueError 一路冒到 initialize()，
            # 插件加载失败，而坏值还躺在配置文件里 —— 每次重启再崩一次。
            schedule_persona_max_chars=i("schedule_persona_max_chars", 200, 8000),
            inject_token_budget=i("inject_token_budget", 200, 20000),
            environment_mode=c("environment_mode", ENVIRONMENT_MODES),
            enable_chat_awareness=b("enable_chat_awareness"),
            show_city_time_in_low_intrusion=b("show_city_time_in_low_intrusion"),
            timezone_city=s("timezone_city"),
            outfit_enabled=b("outfit_enabled"),
            outfit_preset=_clip_text("outfit_preset", s_opt("outfit_preset"), 200),
            outfit_scene_variation=b("outfit_scene_variation"),
            mood_enabled=b("mood_enabled"),
            mood_provider_name=s_opt("mood_provider_name"),
            # 下限必须是 1：0 不是「不敏感」而是**静默冻结全部情绪变化**
            # （mood.py 里 factor = mood_sensitivity / 100.0，0 → 任何消息都激不起波动），
            # 面板上却像个合法的「最不敏感」档位。
            mood_sensitivity=i("mood_sensitivity", 1, 100),
            mood_decay_hours=f("mood_decay_hours", 0.1, 720.0),
            mood_initial_affection=i("mood_initial_affection", 0, 100),
            ccb_libido_min=f_warn("ccb_libido_min", 0.0, 50.0),
            ccb_libido_rise=f_warn("ccb_libido_rise", 0.0, 20.0),
            ccb_affection_min=f_warn("ccb_affection_min", 0.0, 100.0),
            ccb_affection_rise=f_warn("ccb_affection_rise", 0.0, 50.0),
            ccb_affection_deep=f_warn("ccb_affection_deep", 0.0, 100.0),
            ccb_use_arousal=b("ccb_use_arousal"),
            ccb_proactive=b("ccb_proactive"),
            ccb_body_depth_cap_cm=f("ccb_body_depth_cap_cm", 1.0, 18.0),
            ccb_body_sensitivity=i("ccb_body_sensitivity", 0, 100),
            ccb_partner_length_cm=f("ccb_partner_length_cm", 0.0, 30.0),
            ccb_scene_detail=b("ccb_scene_detail"),
            ccb_presence=b("ccb_presence"),
            ccb_use_self_model=b("ccb_use_self_model"),
            ccb_self_model_floor=f("ccb_self_model_floor", 0.0, 1.0),
            ccb_species=s_opt("ccb_species"),
            ccb_body=s_opt("ccb_body"),
            ccb_lead=c("ccb_lead", CCB_LEAD_MODES),
            ccb_aftercare_minutes=i("ccb_aftercare_minutes", 0, 720),
            ccb_scene_log_debug=b("ccb_scene_log_debug"),
            ccb_refractory_libido=f("ccb_refractory_libido", 0.0, 30.0),
        ccb_allowed_users=_as_str_tuple(pick("ccb_allowed_users")),
            intimate_enabled=b("intimate_enabled"),
            intimate_pace=c("intimate_pace", INTIMATE_PACES),
            intimate_traits_enabled=b("intimate_traits_enabled"),
            intimate_traits_spec=s_opt("intimate_traits_spec"),
            intimate_pace_instant=b("intimate_pace_instant"),
            # ── 认主 ──
            master_enabled=b("master_enabled"),
            master_qq=_as_str_tuple(pick("master_qq")),
            master_title=s_opt("master_title"),
            master_impersonation_guard=b("master_impersonation_guard"),
            master_deny_claim=b("master_deny_claim"),
            master_answer_question=b("master_answer_question"),
            master_memory_enable=b("master_memory_enable"),
            master_alias_enable=b("master_alias_enable"),
            master_alias_pool=_as_str_tuple(pick("master_alias_pool")),
            master_absence_enable=b("master_absence_enable"),
            master_absence_days=i("master_absence_days", 1, 365),
            master_anniversary_enable=b("master_anniversary_enable"),
            master_password_enable=b("master_password_enable"),
            master_password_word=s_opt("master_password_word"),
            master_password_note=s_opt("master_password_note"),
            master_defend_enable=b("master_defend_enable"),
            master_defend_probability=f("master_defend_probability", 0.0, 1.0),
            master_defend_cooldown_minutes=i("master_defend_cooldown_minutes", 0, 1440),
            master_defend_note=s_opt("master_defend_note"),
            master_mention_in_group=b("master_mention_in_group"),
            mood_initial_libido=i("mood_initial_libido", 0, 50),
            mood_initial_aggression=i("mood_initial_aggression", 0, 50),
            mood_affection_override=_as_str_tuple(pick("mood_affection_override")),
            mood_affection_delta_cap=i("mood_affection_delta_cap", 1, 10),
            # 下限是 2：1 会让「一句孤立的难听话就扣好感」——那正是本项要关掉的行为，
            # 面板上的 1 看起来只是个「更严格」的档位，实际把这条规则整条关掉。
            mood_negative_streak_required=i("mood_negative_streak_required", 2, 10),
            mood_negative_softening=b("mood_negative_softening"),
            mood_recovery_bonus=b("mood_recovery_bonus"),
            cooling_enabled=b("cooling_enabled"),
            cooling_affection=i("cooling_affection", 0, 100),
            cooling_minutes=i("cooling_minutes", 1, 1440),
            cooling_no_proactive_days=i("cooling_no_proactive_days", 0, 30),
            mood_log_enabled=b("mood_log_enabled"),
            mood_log_max_entries=i("mood_log_max_entries", 1, 1000),
            mood_log_threshold_affection=f("mood_log_threshold_affection", 0.0, 1.0),
            mood_log_threshold_libido=f("mood_log_threshold_libido", 0.0, 1.0),
            mood_log_threshold_aggression=f("mood_log_threshold_aggression", 0.0, 1.0),
            mood_update_timeout=f("mood_update_timeout", 5.0, 600.0),
            mood_tag_enabled=b("mood_tag_enabled"),
            mood_use_llm_for_delta=b("mood_use_llm_for_delta"),
            mood_provider_cooldown_minutes=i("mood_provider_cooldown_minutes", 0, 1440),
            # 必须走 b()：`bool(src.get(...))` 让任何非空字符串都为真，
            # 手改 JSON 写成 "false"/"0" 会把 ccb 开关**意外打开**。
            ccb=b("ccb"),
            mood_llm_interval_messages=i("mood_llm_interval_messages", 1, 100),
            mood_group_llm_interval_messages=i("mood_group_llm_interval_messages", 1, 200),
            mood_llm_batch_max=i("mood_llm_batch_max", 1, 30),
            mood_llm_message_chars=i("mood_llm_message_chars", 50, 2000),
            mood_enabled_in_group=b("mood_enabled_in_group"),
            mood_data_retention_days=i("mood_data_retention_days", 0, 365),
            stale_user_retention_days=i("stale_user_retention_days", 0, 365),
            auto_nickname=b("auto_nickname"),
            auto_identify_user=b("auto_identify_user"),
            social_energy_enabled=b("social_energy_enabled"),
            social_energy_consumption_per_msg=f("social_energy_consumption_per_msg", 0.0, 1.0),
            social_energy_recovery_per_minute=f("social_energy_recovery_per_minute", 0.0, 3.0),
            social_energy_reset_hour=i("social_energy_reset_hour", -1, 23),
            social_energy_recovery_interval_seconds=i("social_energy_recovery_interval_seconds", 60, 300),
            process_min_duration=i("process_min_duration", 1, 240),
            process_max_duration=i("process_max_duration", 5, 1440),
            process_history_limit=i("process_history_limit", 1, 200),
            night_mode_enabled=b("night_mode_enabled"),
            night_start_hour=i("night_start_hour", 0, 23),
            night_end_hour=i("night_end_hour", 0, 23),
            show_sleep_window=b("show_sleep_window"),
            night_deep_sleep_ratio=f("night_deep_sleep_ratio", 0.1, 1.0),
            debug_mode=b("debug_mode"),
            holidays=_as_mapping_tuple(pick("holidays")),
            state_flush_interval_seconds=i("state_flush_interval_seconds", 1, 60),
            last_interaction_threshold_minutes=i("last_interaction_threshold_minutes", 0, 1440),
            last_interaction_mode=c("last_interaction_mode", LAST_INTERACTION_MODES),
            sibling_window_seconds=f("sibling_window_seconds", 1.0, 86400.0),
            sibling_max_turns=i("sibling_max_turns", 1, 50),
            soma_enabled=b("soma_enabled"),
            body_tick_seconds=i("body_tick_seconds", 15, 600),
            sleep_need_hours=f("sleep_need_hours", 3.0, 14.0),
            max_sleep_hours=f("max_sleep_hours", 0.0, 24.0),
            meal_interval_hours=f("meal_interval_hours", 1.5, 12.0),
            sitting_discomfort_minutes=i("sitting_discomfort_minutes", 15, 600),
            desire_refill_hours=f("desire_refill_hours", 0.5, 72.0),
            weather_affects_body=b("weather_affects_body"),
            contract_enabled=b("contract_enabled"),
            schedule_follow_night_window=b("schedule_follow_night_window"),
            # v2.28.9：日程保鲜期/打断/续做（区间与 schema 的 minimum/maximum 一致）。
            schedule_interrupt_ttl_minutes=i("schedule_interrupt_ttl_minutes", 10, 720),
            schedule_event_ttl_minutes=i("schedule_event_ttl_minutes", 5, 360),
            schedule_continue_minutes=i("schedule_continue_minutes", 10, 240),
            schedule_pause_ttl_minutes=i("schedule_pause_ttl_minutes", 15, 720),
            schedule_interrupt_quiet_minutes=i("schedule_interrupt_quiet_minutes", 0, 720),
            schedule_interrupt_cooldown_minutes=i("schedule_interrupt_cooldown_minutes", 0, 720),
            schedule_interrupt_on_call=b("schedule_interrupt_on_call"),
            # v3.1.4：收尾沉默守卫（区间与 schema 的 minimum/maximum 一致）。
            closing_guard_enabled=b("closing_guard_enabled"),
            closing_guard_window_seconds=i("closing_guard_window_seconds", 60, 7200),
            closing_guard_prompt_enabled=b("closing_guard_prompt_enabled"),
            # v3.1.5：注入侧证据卡总开关（默认开，关掉整块不出现）。
            opportunity_evidence_enabled=b("opportunity_evidence_enabled"),
        greeting_opportunity_enabled=b("greeting_opportunity_enabled"),
        )
        if cfg.night_mode_enabled and cfg.night_start_hour == cfg.night_end_hour:
            # 起止相同 = 窗口长度 0 = **没有夜里**（不是「全天算夜里」）：睡眠债不再累积、
            # 昼夜低谷不再锚定。面板与 hint 都看不出这一点，至少要留一条日志。
            logger.warning(
                "night_start_hour 与 night_end_hour 都是 %d：夜间窗口长度为 0，"
                "等于关闭夜间窗口（不攒睡眠债、昼夜低谷不锚定）。要关夜间请用 night_mode_enabled",
                cfg.night_start_hour,
            )
        # 间隔是 min≤max 的一对，而面板/命令行都只能改其中一项：只改下限会造出
        # 「120~60」的倒置区间，抽随机时 hi<=lo 静默退化成固定值，诊断还按自己的口径
        # 打印。钳制放在解析层（面板与命令行都经过这里），只在内存里改，不回写面板。
        # 只在「上限是真实上限」时钳：max=0 是合法档（不随机，固定按 min），把它抬到
        # min 会让面板写 0 变成 30~30，与 INT_SETTING_RANGES 的 0 下限冲突。
        if (
            cfg.schedule_max_interval_minutes > 0
            and cfg.schedule_min_interval_minutes > cfg.schedule_max_interval_minutes
        ):
            logger.warning(
                "schedule_min_interval_minutes=%d 大于 schedule_max_interval_minutes=%d："
                "已把上限钳到 %d，避免倒置区间",
                cfg.schedule_min_interval_minutes,
                cfg.schedule_max_interval_minutes,
                cfg.schedule_min_interval_minutes,
            )
            # 配置是 frozen dataclass：只能换一个新实例，不能就地赋值。
            cfg = replace(
                cfg, schedule_max_interval_minutes=cfg.schedule_min_interval_minutes
            )
        return cfg

    # ------------------------------------------------------------------
    # 作息窗口：夜间窗口 = 她的生物钟夜，不是「回复语气开关」那么简单
    # ------------------------------------------------------------------

    @property
    def night_span_hours(self) -> float:
        """夜间窗口的长度（小时）。关掉夜间模式或 start==end 时为 0。"""
        if not self.night_mode_enabled:
            return 0.0
        start, end = self.night_start_hour, self.night_end_hour
        if start == end:
            return 0.0
        return float((end - start) % 24)

    # 「夜间窗口的中点」曾经也在这里实现过一份（night_mid_hour），生产代码零引用、
    # 且 start==end 时返回 start 而 night_span_hours 返回 0，同族属性互相矛盾。
    # 唯一真实来源是 soma._night_mid_hour()（它按**生物钟夜**算，见 services/soma.py）。

    @property
    def sleep_relief_per_hour(self) -> float:
        """睡着时每小时清掉多少睡眠压力。

        定义成「睡够 sleep_need_hours 正好把一夜的困意从满清到 0」，这样那项配置
        真正管的是她睡多久算睡饱，而不是像以前那样只是个面板上的数字。
        """
        return min(34.0, max(5.0, 100.0 / max(1.0, self.sleep_need_hours)))

    @property
    def sleep_debt_gain_per_hour(self) -> float:
        """该睡的时候醒着，每小时欠下多少小时的觉。

        夜间窗口本来就比 sleep_need_hours 短的人，同样熬一小时更补不回来：窗口 6 小时
        却需要睡 8 小时的人，熬夜的代价按 8/6 放大。窗口够长时退化为 1 倍。
        """
        span = self.night_span_hours
        if span <= 0.0:
            return 1.0
        return min(3.0, max(1.0, self.sleep_need_hours / span))

    @property
    def granularity_minutes(self) -> int:
        return GRANULARITY_MINUTES.get(self.schedule_time_granularity, 15)

    @property
    def schedule_provider_ids(self) -> tuple[tuple[str, str], ...]:
        chain: list[tuple[str, str]] = []
        seen: set[str] = set()
        for label, pid in (
            ("首选模型", self.schedule_provider_name),
            ("备用模型", self.schedule_fallback_provider_name),
        ):
            if pid and pid not in seen:
                seen.add(pid)
                chain.append((label, pid))
        return tuple(chain)

    @property
    def mood_provider_ids(self) -> tuple[tuple[str, str], ...]:
        if self.mood_provider_name:
            return (("情绪模型", self.mood_provider_name),)
        return self.schedule_provider_ids

    def preset_role_id_list(self) -> tuple[str, ...]:
        """预置角色 QQ（去重、去空）。

        面板上是字符串，逗号/分号/空白/换行都认；旧存档里如果是列表也吃。
        解析出问题就当没配——一个配置项写错不该让所有角色都起不来。
        """
        raw = self.preset_role_ids
        chunks: list[str] = []
        if isinstance(raw, str):
            chunks = re.split(r"[,，;；\s]+", raw)
        elif isinstance(raw, Iterable):
            chunks = [str(item) for item in raw]
        out: list[str] = []
        seen: set[str] = set()
        for chunk in chunks:
            pid = str(chunk).strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            out.append(pid)
        return tuple(out)

    def is_night_hour(self, hour: int) -> bool:
        start, end = self.night_start_hour, self.night_end_hour
        if start == end:
            return False
        if start < end:
            return start <= hour < end
        return hour >= start or hour < end

    def is_deep_sleep(self, hour: int) -> bool:
        if not self.night_mode_enabled:
            return False
        start, end = self.night_start_hour, self.night_end_hour
        if start == end:
            return False
        if start < end:
            total_hours = end - start
            offset = hour - start
        else:
            total_hours = 24 - start + end
            offset = hour - start
            if offset < 0:
                offset += 24
        ratio = max(0.1, min(1.0, self.night_deep_sleep_ratio))
        deep_hours = total_hours * ratio
        return 0 <= offset < deep_hours

    def is_admin(self, sender_id: str) -> bool:
        return str(sender_id) in self.admin_qq

    def affection_override_for(self, qq: str) -> float | None:
        target = str(qq)
        for entry in self.mood_affection_override:
            # 面板的 hint 曾经教「一个条目里用英文逗号分隔多条」，而 list 编辑器里
            # 一个条目就是一条——照那句 hint 填的人拿到的是 "123:100,456:50" 整串，
            # 不拆的话 `float()` 抛错、**两条设置一起静默失效**。两种写法都认。
            for item in re.split(r"[,，]", str(entry)):
                if ":" not in item:
                    continue
                key, _, raw = item.partition(":")
                if key.strip() != target:
                    continue
                try:
                    return max(0.0, min(100.0, float(raw.strip())))
                except ValueError:
                    return None
        return None

    def cycle_phase_index(self, cycle_day: int) -> int:
        """把周期第几天映到 8 个阶段之一（按 28 天标准轴缩放，返回值 0..7）。

        阶段划分（标准 28 天）：
          1-5 月经期 / 6-8 卵泡早期 / 9-11 卵泡中期 / 12-13 卵泡晚期 /
          14 排卵期 / 15-19 黄体早期 / 20-22 黄体中期 / 23-28 黄体晚期。
        cycle_length 不是 28 时按比例缩放到这条标准轴上，所以自定义周期照样能用。
        """
        length = max(1, self.cycle_length)
        # 第几天可能来自状态文件/外部输入，非数值不该让整条取值链抛出去：
        # 同文件其它取值都做了兜底，这里以前是唯一的例外（`phase_recovery_multiplier`
        # 直接调它，调用方没有 try）。
        day_number = _as_int(cycle_day, 1)
        day = ((day_number - 1) % length) * 28.0 / length + 1
        for upper, idx in ((5, 0), (8, 1), (11, 2), (13, 3), (14, 4), (19, 5), (22, 6)):
            if day <= upper:
                return idx
        return 7

    def phase_recovery_multiplier(self, cycle_day: int) -> float:
        idx = self.cycle_phase_index(cycle_day)
        multipliers = self.energy_recovery_phase_multipliers
        return multipliers[idx] if idx < len(multipliers) else 1.0

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f_ in fields(self):
            value = getattr(self, f_.name)
            if f_.name == "weather_api_key":
                value = f"<已设置 {len(value)} 字符>" if value else "<未设置>"
            out[f_.name] = value
        return out


DEFAULTS = HumanoidConfig()

# 旧版本写死的天气城市。v2.14 起 weather_location 默认留空（直接用她感知的所在城市），
# 但 AstrBot 更新配置只补缺不覆盖，老用户会永远停在 Heyuan,CN 上——于是「她在北京」
# 但「她那边天气是河源」。
LEGACY_WEATHER_LOCATION = "Heyuan,CN"
# v2.16.7 之前的日程默认：时段数 16、旧偏好文案。
LEGACY_SCHEDULE_MAX_SLOTS = 16
LEGACY_SCHEDULE_PROMPT_EXTRA = "休闲日常，愉快的生活。"
# v2.27.2 之前的初始好感默认值。46 起步偏亲（叠加当时的单句 2 分收益，“几个指令”就能起两度）；
# 改成中性起点 35。
LEGACY_MOOD_INITIAL_AFFECTION = 46
# v3.1.0 又把初始好感从 35 提到 55：35 比插件自己的亲密门槛（`ccb_affection_min`
# =50）还低 15 分，新用户起步就够不到。但 AstrBot 只补缺不覆盖，老用户的 35 会
# 一直留着；而 46 被归进「用户合法选择」只提醒不改，35 更没机会动。实测线上就是
# 停在 35：4127 个用户里 4086 个从没有过情绪档案，有档案的也普遍卡在 35 附近。
# 35 只作为默认值存在过（v2.27.2 → v3.1.0），没有任何一版把它当推荐值，所以
# 按「可判定的旧默认」处理，一次性迁到当前默认。
LEGACY_MOOD_INITIAL_AFFECTION_NEUTRAL = 35
# v2.14 之前的周期恢复倍率是 6 段；现在按 8 个阶段取值，6 段会被 `_phase_multipliers`
# 整表退回默认并**每次启动刷一条 WARN**（现网 6 个日志合计 114 次），用户自定义的 6 个
# 倍率永久失效。长度=6 与现在的语义严格冲突（6 个数写不出 8 段），可以判定为旧格式
# 安全迁移，并写回配置让面板与真实行为一致（P2-31）。
LEGACY_PHASE_MULTIPLIER_COUNT = 6

# 「旧默认值本身就是一个合法的用户选择」的项（P2-10）。无法与「从没动过的旧默认」
# 区分：AstrBot 在插件初始化**之前**就构造 AstrBotConfig 并调用 check_config_integrity，
# 把 schema 里的全部默认值补进配置再 save_config()——所以 `raw_config` 永远包含全部键，
# 「键存在」不能证明用户写过。这些项不再按「等于旧默认」静默改掉，只记一条 INFO；
# 调用方只有拿到 `explicit_keys`（能证明用户显式设置过）时才可能安全迁移。
_USER_CHOICE_LEGACY_DEFAULTS: dict[str, Any] = {
    "mood_initial_affection": LEGACY_MOOD_INITIAL_AFFECTION,
    "schedule_max_slots": LEGACY_SCHEDULE_MAX_SLOTS,
    "schedule_prompt_extra": LEGACY_SCHEDULE_PROMPT_EXTRA,
    # v3.1.12：群消息不再耗电，社交能量的消耗/回血默认值也一起放宽（0.5→0.1、
    # 1.0→3.0）。老用户盘上还是旧值，AstrBot 只补缺不覆盖，所以只提醒不代改。
    "social_energy_consumption_per_msg": 0.5,
    "social_energy_recovery_per_minute": 1.0,
}
# **不收枚举项**：`inject_activity_context` 的 `"low"` 不在 `INJECT_MODES` 里，
# `from_raw` 会把它判成非法值并退回 `"medium"`；把它列在「用户合法选择」里，等于
# 同一个值在一处非法、在另一处被当作正当选择（配置 F1）。这里只收「旧默认值本身
# 也是当前合法取值」的数值项。


def _phase_multiplier_count(value: Any) -> int:
    """周期恢复倍率列表里到底有几个数；不是列表（或坏值）返回 -1。"""
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        return -1
    try:
        return len(list(value))
    except TypeError:
        return -1


def _looks_like_legacy_default(current: Any, legacy: Any) -> bool:
    """当前值是否**恰好**还是某个旧默认值（只用于「要不要提醒」，不再据此改配置）。"""
    if isinstance(legacy, str):
        return isinstance(current, str) and current.strip() == legacy.strip()
    if isinstance(legacy, bool):
        return current is legacy
    if isinstance(legacy, (int, float)) and not isinstance(current, bool):
        try:
            return float(current) == float(legacy)
        except (TypeError, ValueError):
            return False
    return current == legacy


def _notify_user_choice_not_migrated(key: str, legacy: Any, new_value: Any) -> None:
    """用户显式合法选择 = 旧默认值时：保留现值，只 INFO 说明为什么不动（P2-10）。"""
    logger.info(
        "配置项 %s 仍是旧默认值 %r：这个值本身就是合法的手动选择，无法与「从没改过的"
        "旧默认」区分，为避免覆盖你的显式设置本次不自动迁移（新默认 %r）。如需使用新默认，"
        "请在面板里手动修改。",
        key,
        legacy,
        new_value,
    )


def plan_default_migrations(
    raw: Mapping[str, Any] | None,
    *,
    applied: Iterable[str] | None = None,
    explicit_keys: Iterable[str] | None = None,
) -> dict[str, Any]:
    """算出需要一次性提升的旧默认值（**只含能确定是旧默认值的项**）。

    AstrBot 的 `check_config_integrity` 只在键缺失时插默认值，已有值一律保留，所以调
    默认值对老用户完全无效。但「当前值 == 旧默认值」**不能**证明用户没动过它：
    AstrBot 在插件初始化前就把 schema 默认值全部补进配置并落盘（见
    astrbot/core/config/astrbot_config.py 的 check_config_integrity），初始部署那一刻
    配置文件里就已经是一份完整的旧默认值。

    因此这里分两类处理（P2-10）：

    1. **可判定**：6 段的周期恢复倍率（结构上已经不是现在能用的格式）→ 自动迁移；
       `weather_location` 与 `timezone_city` 对不上**只提醒、不改值**（见下方说明）；
    2. **用户合法选择**：初始好感 46、时段数 16、旧偏好文案、作息窗口 23/6 且跟随
       开着 → **不自动改**，只 INFO 说明。这些值无法与「没动过的旧默认」区分，以前的
       实现会静默覆盖用户的显式选择。（枚举项不收：非法枚举值由 `from_raw` 退回默认，
       不能同时又当作「合法的旧选择」。）

    `applied` / `explicit_keys` 是调用方可选传入的：前者来自 `.defaults-migrated`
    标记（已应用过的键），后者是能证明用户显式设置过的键；命中的键一律跳过。
    `explicit_keys` 目前**只有测试会传**（生产调用点 `main.py` 不传）——它是给
    「用户明确改过这个键」留的口子，不是现役逻辑。
    """
    src: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    skip = {str(key) for key in (applied or ())} | {
        str(key) for key in (explicit_keys or ())
    }
    changes: dict[str, Any] = {}

    # ── 可判定类：自动迁移 ──────────────────────────────────────────
    weather = str(src.get("weather_location") or "").strip()
    city = str(src.get("timezone_city") or "").strip()
    if (
        "weather_location" not in skip
        and weather == LEGACY_WEATHER_LOCATION
        and city
        and city != DEFAULT_CITY_PLACEHOLDER
    ):
        # 她改了所在城市却没改天气城市：以前这里直接把 weather_location 清空。
        # 那是一次**不可逆的数据丢失**——`""` 落盘后旧值就没了，而「清空」本身
        # 也不保证天气能用（天气服务对空值的处理是"用 IP 定位"，与她所在城市无关）。
        # 用户填过的值只能由用户自己改：保留原值，只提醒两处要对上。
        logger.warning(
            "weather_location=%r 与当前所在城市 %r 不一致：已保留原值。"
            "天气会按这个城市取；要改成所在城市请在面板里手动修改",
            weather,
            city,
        )
    if (
        "energy_recovery_phase_multipliers" not in skip
        and _phase_multiplier_count(src.get("energy_recovery_phase_multipliers"))
        == LEGACY_PHASE_MULTIPLIER_COUNT
    ):
        # P2-31：6 段旧值写不出 8 个阶段，代码侧每次启动都会整表退回默认并 WARN。
        # 这里主动写回 8 段新默认，让配置与真实行为一致、告警消失。
        changes["energy_recovery_phase_multipliers"] = list(
            DEFAULTS.energy_recovery_phase_multipliers
        )
        logger.info(
            "energy_recovery_phase_multipliers 仍是旧版 6 段格式：已迁移为 8 段默认值 %r",
            changes["energy_recovery_phase_multipliers"],
        )

    # 35 是「中性起点」时代的默认值，只在 v2.27.2→v3.1.0 之间作为出厂值存在过，
    # 而它低于插件自己的亲密门槛，等于新用户起步就够不到功能。这一类能判定是
    # 旧默认（不是推荐值），按可判定类迁移。
    if (
        "mood_initial_affection" not in skip
        and _looks_like_legacy_default(
            src.get("mood_initial_affection"), LEGACY_MOOD_INITIAL_AFFECTION_NEUTRAL
        )
    ):
        changes["mood_initial_affection"] = DEFAULTS.mood_initial_affection
        logger.info(
            "mood_initial_affection 仍是旧默认值 35（低于亲密门槛 %r）：已迁移为新默认 %r",
            getattr(DEFAULTS, "ccb_affection_min", None),
            changes["mood_initial_affection"],
        )

    # ── 用户合法选择类：保留现值，只提醒 ────────────────────────────
    for key, legacy in _USER_CHOICE_LEGACY_DEFAULTS.items():
        if key in skip:
            continue
        if _looks_like_legacy_default(src.get(key), legacy):
            _notify_user_choice_not_migrated(key, legacy, getattr(DEFAULTS, key, None))
    if (
        "schedule_follow_night_window" not in skip
        and src.get("schedule_follow_night_window") is True
        and _looks_like_legacy_default(src.get("night_start_hour"), 23)
        and _looks_like_legacy_default(src.get("night_end_hour"), 6)
    ):
        # 真去改过夜间窗口的人大概正是要锁作息；而「跟随开着 + 出厂 23/6」也可能是
        # 用户显式选的手动值，同样无法区分。保留现值，由用户自己在面板里决定。
        _notify_user_choice_not_migrated(
            "schedule_follow_night_window", True, False
        )
    return changes


class ConfigBox:
    """可热重载的配置持有者。

    插件里所有地方都拿 `lambda: box()` 读配置，/拟人 重载 只需换掉内部实例就全链路生效。
    v2.13.2 里 main.py 自有一份 `self._config`，engine 又拿原始 dict 自己重新解析，
    于是 `HumanoidEngine.reload_config()` 看起来能热重载、实际影响不到任何行为，而且
    `environment_allows()` 这种每条消息都会走的方法在每条消息上重新解析一遍 90 个字段。
    """

    __slots__ = ("_raw", "_value", "_load_error")

    def __init__(self, raw: Mapping[str, Any] | None) -> None:
        self._raw = raw
        self._load_error = ""
        self._value = self._parse(raw)

    def _parse(self, raw: Mapping[str, Any] | None) -> HumanoidConfig:
        """解析配置，**任何异常都不许把插件带崩**。

        113 个字段现在全部走 `i()/f()/b()/s()/c()` 这些带兜底的助手，正常抛不出来。
        这里再兜一层，是因为代价不对等：异常会顺着 `main.py` 的 `initialize()` 冒到
        AstrBot，结果是**整个插件加载失败**，而坏值还躺在配置文件里 —— 每次重启都再崩
        一次，用户只能手改 JSON 才能恢复。宁可退回默认值，并在日志里喊一声。
        """
        try:
            self._load_error = ""
            return HumanoidConfig.from_raw(raw)
        except Exception as exc:  # noqa: BLE001 - 兜底就是为了不让插件起不来
            self._load_error = f"{type(exc).__name__}: {exc}"
            logger.error(
                "配置解析失败，已整体退回默认值，请检查配置项：%s", self._load_error, exc_info=True
            )
            return HumanoidConfig()

    def __call__(self) -> HumanoidConfig:
        return self._value

    @property
    def value(self) -> HumanoidConfig:
        return self._value

    @property
    def load_error(self) -> str:
        """上次解析失败的原因；空串表示正常。`/拟人 诊断` 用它告诉用户配置有问题。"""
        return self._load_error

    @property
    def raw(self) -> Mapping[str, Any] | None:
        return self._raw

    def reload(self, raw: Mapping[str, Any] | None = None) -> HumanoidConfig:
        if raw is not None:
            self._raw = raw
        self._value = self._parse(self._raw)
        return self._value