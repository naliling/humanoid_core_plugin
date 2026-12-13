"""醒后自然早安话题模块：纯标准库轻量模块。

设计原则：
- 属于常规主动开口的话题线之一，不做独立定时打卡；
- 开作息时仅在夜间实际睡醒后的有限窗口内生效（最晚中午 12:30，排除通宵与白天补睡）；
  关作息时按早晨 06:00–11:00 生效，并以 05:00 作为「今早起点」防半夜聊天误伤；
- 自然早安识别按子句判定，严格排除否定/未醒、问句/反问、第三方/过去未来假设、同形词与成语撞词；
- 群聊严格隔离隐私：绝不带入私聊梦境、半夜吵醒委屈或私密亲昵语境；
- 去打卡模板化：禁止「醒了吗 / 起没起 / 起床了吗 / 吃早饭没 / 忙不忙 / 有空吗」这类机械问候。

本文件改编自 astrbot_plugin_fish_heart v0.5.8（MIT License，Copyright (c) 2026 LLL, Vivy33），
已按 humanoid_core Pro 的分层架构修改：状态改由本插件的 user_state 持有，
外部依赖（情绪 / 日程 / 记忆 / 代词适配）改由调用方注入。原始许可见仓库根 LICENSE。
"""

from __future__ import annotations

from datetime import datetime
import random
import re
from typing import Any, Callable

# ---------------- 窗口与概率常量 ----------------

MORNING_WINDOW_HOURS = 3.0            # 开作息实际睡醒后 3 小时内
MORNING_CUTOFF_MINUTE = 12 * 60 + 30  # 开作息本地时钟硬上限 12:30（12:31 起不触发）
NO_SLEEP_START_MINUTE = 6 * 60        # 关作息早晨起点 06:00
NO_SLEEP_END_MINUTE = 11 * 60         # 关作息早晨截止 11:00（不含 11:00）
NO_SLEEP_CYCLE_ANCHOR_HOUR = 5        # 关作息「今早起点」05:00（防半夜道晚安误算今早聊过）
MORNING_LANE_PICK_PROB = 0.75         # 满足条件时优先抽中自然早安话题线的概率
MORNING_DREAM_BLEND_PROB = 0.50       # 私聊有清晰未分享梦境时顺带融合进早安的概率
MORNING_PROACTIVE_BOOST = 0.10        # 满足早安条件时常规主动开口概率轻微上浮

# ---------------- 自然早安词法规则（四重反例排除） ----------------

# 按子句切分并保留末尾问号，使“昨天没说早安，今天早安呀”“早安，醒了吗？”按子句独立判定
_MORNING_CLAUSE_RE = re.compile(r"[^，,。！!？?；;\n]+[？?]?")

# 谈论功能/配置或回顾“说过/发过早安”（并非当下自然道早安）
_MORNING_META_RE = re.compile(
    r"(?:早安(?:功能|模式|提示|机制|开关|测试|模板|文案|脚本|配置|触发|消息|话题|打卡|问候|词|线|逻辑|规则)"
    r"|(?:说|道|发|打)(?:过|完)(?:一声|一句|个)?(?:早安|早上好|晨安)"
    r"|(?:功能|机制|触发|测试|配置|开关|代码|逻辑|规则))"
)

# (d) 同形词与成语撞词：先剔除再做正例匹配，防止误伤
_MORNING_HOMOGRAPH_RE = re.compile(
    r"(?:早点(?:睡|休息|去睡|回家|出发|来|走|吃|摊|铺|店)?|早些(?:睡|休息)?|"
    r"早知道|早晚|早就|趁早|提早|尽早|过早|迟早|及早|古早|老早|一大早|大清早|清早|"
    r"早饭|早餐|早茶|早市|早高峰|早班|早课|早八|早九|早十|早退|早操|早自习|早读|早会|早报|"
    r"早春|早秋|早冬|早夏|早年|早期|早先|早日|早熟|早恋|早产|早衰|早逝|早夭|早婚|早教|"
    r"早睡早起|早起早睡|起早贪黑|早出晚归|早知今日|早有耳闻|早有预料|"
    r"起床气|起床困难户|早起困难户|"
    r"醒酒|醒脑|醒目|醒神|醒脾|醒狮|醒悟|醒觉|醒面|醒发|醒茶|醒木|醒世|"
    r"清醒|提醒|唤醒|吵醒|惊醒|苏醒|叫醒|闹醒|震醒|冻醒|热醒|饿醒|痛醒|疼醒|哭醒|笑醒|吓醒|气醒|"
    r"点醒|警醒|猛醒|顿醒|微醒|半醒|未醒|不醒|催醒|弄醒|拍醒|摇醒|踢醒|敲醒|喊醒|打醒|泼醒|浇醒|"
    r"醉醒|酒醒|梦醒|如梦初醒|大梦初醒|半梦半醒|昏迷不醒)"
)

# (a) 否定与未醒（含前置否定与话题前置后置否定）
_MORNING_NEG_RE = re.compile(
    r"(?:千万别|先别|可别|别|不要|不用|不必|不想|不愿|不肯|不准|不许|不能|不算|不是|并非|"
    r"还没有|还没|还未|未|没有|没|忘了|忘记了|忘记|懒得|拒绝|少)"
    r"(?:完全|彻底|真正|怎么|太|给我|跟我|对我|和你|跟你|向你|向他|再|老|总|先|早点|这么早|乱|瞎)?"
    r"(?:说|道|发|打|回|喊|问|叫|讲)?(?:过|完)?(?:一声|一句|个)?"
    r"(?:早安|早上好|晨安|早呀|早啊|早哇|早噢|早喔|早哦|早啦|"
    r"睡醒|醒过来|醒来|醒着|醒啦|醒了|醒|起床了|起床啦|起床|早起啦|早起了|早起)"
    r"|(?:早安|早上好|晨安|早呀|早啊)(?:都|也|还|一直|先|就)?(?:千万别|先别|可别|别再|别|不要|不用|不必|不想|不愿|不肯|不准|不许|不能|不算|不是|还没有|还没|没有|没|不|懒得|少)(?:再|老|总|给我|跟我|对我|和你|跟你)?(?:说|道|发|打|回|讲|听|要|算)"
    r"|(?:早安|早上好|晨安)(?:都|也)?(?:不算|不是)"
    r"|(?:醒|起床|早起)(?:都|也|还)?(?:还没有|还没|没有|没)(?:醒|起|起床)"
    r"|(?:时间|现在|已经)?不早(?:了|啦)?"
    r"|不想起(?:来|床)?|起不来|醒不来"
)

# (b) 问句与反问
_MORNING_Q_WORDS_RE = re.compile(
    r"(?:是不是|有没有|有没|要不要|要不|能不|行不|好不|算不算|算不|"
    r"怎么|咋|为啥|为什么|干嘛|干吗|凭什么|凭啥|难道|岂不是|何必|"
    r"几点|什么时候|啥时候|哪天|哪里|哪儿|谁|多少|多久|多早|"
    r"醒没醒|醒不醒|起没起|起不起|起床没起床|早不早|说没说|道没道|发没发)"
)
_MORNING_TAIL_Q_RE = re.compile(
    r"(?:(?:早安|早上好|晨安|早起|起床|起来|睡醒|刚醒|才醒|醒过来|醒来|醒|早)(?:了|过)?(?:吗|么|没(?:有)?)"
    r"|(?:吗|么|了没|起床没|早安没|醒没))(?:[呀啊呢哦噢哇]?)(?=$|[？?！!~～\s])"
)

# (c) 第三方与过去/未来/假设/习惯/条件
_MORNING_PAST_FUTURE_IF_RE = re.compile(
    r"(?:昨天|昨儿|昨晚|昨夜|前天|大前天|前几天|上周|上个月|去年|之前|以前|从前|上次|那次|那天|当时|曾经|"
    r"明天|明儿|明早|后天|大后天|下周|下个月|明年|下次|改天|以后|今后|将来|"
    r"如果|要是|假如|假使|倘若|万一|假设|哪怕|就算|即使)"
)
_MORNING_COND_OR_HABIT_RE = re.compile(
    r"(?:等(?:到|会|会儿)?[^，,。！!？?；;\n]{0,4}(?:醒|起床)"
    r"|(?:睡醒|醒|起床)了?(?:再|之后|以后|告诉我|跟我说|叫我|找我|回我|聊|发消息|记得)"
    r"|(?:睡醒|醒|起床)了就(?:回|找|叫|告诉|跟|发|聊)"
    r"|(?:每天|天天|平时|平常|总是|经常|习惯|从来)(?:都)?[^，,。！!？?；;\n]{0,4}(?:早安|早上好|早起|起床|醒)"
    r"|(?:打算|准备|计划|争取|决定|记得)(?:明天|明早|以后|每天|天天)?(?:早起|起床|说早安|道早安))"
)
_MORNING_THIRD_PARTY_RE = re.compile(
    r"(?:室友|舍友|同学|同事|朋友|家人|我爸|我妈|老爸|老妈|爸妈|父母|我哥|我姐|我弟|我妹|"
    r"儿子|女儿|孩子|小孩|猫|狗|宠物|别人|人家|旁人|路人|群友|老板|领导|老师|前任|"
    r"他们|她们|它们|他人|(?<!其)(?<!吉)(?<!利)(?<!排)他|她|它)"
)

# 正例匹配：自然早安与刚醒/起床表达
_MORNING_EXPLICIT_RE = re.compile(
    r"(?:早安|晨安|\bgood\s+morning\b"
    r"|早上好(?!冷|热|累|忙|困|饿|吵|挤|堵|晒|凉|闷|难|烦|惨|久|早|晚|多|少|大|小|贵|远|近|高|低|快|慢|奇|怪|痛|疼|晕|渴|无聊|尴尬|离谱|开心|难受|舒服|安静|清静|凉快|暖和|惬意|想|美|香|黑|亮|暗|雾|湿|潮|干|吃)"
    r"|上午好(?=$|[呀啊哇噢喔哦啦呐~～!！\s]))",
    re.IGNORECASE,
)
_MORNING_ZAO_PARTICLE_RE = re.compile(
    r"(?<![不还太好真很挺超蛮怪最更越偏较满忒可老一清大这那多么得提尽过迟趁及古"
    r"点些略稍微才仍尚颇够算嫌怕为起赶天特别极巨贼死在实常分外当于免此来走买说睡去回退发下离到])"
    r"早(?:呀|啊|哇|噢|喔|哦|哟|呐|哒|啦|鸭|吖|喵|嘞)"
)
_MORNING_BARE_ZAO_RE = re.compile(
    r"^(?:(?:哈喽|嗨|嘿|hi|hello|大家|各位|宝|宝贝|老婆|老公|亲爱的)\s*)?早早?(?:\s*[~～!！.。…]*)$",
    re.IGNORECASE,
)
_MORNING_WAKE_HIT_RE = re.compile(
    r"(?:早起(?:啦|了)(?!吗|么|没)"
    r"|(?:刚|才|已|已经)起床|起床(?:啦|了)"
    r"|(?:刚|才)睡?醒(?!酒|脑|目|神|狮|悟|觉|面|发|茶|木|世|脾)"
    r"|(?<![清提唤吵惊苏叫闹震冻热饿痛疼哭笑吓气点警猛顿微半未不催弄拍摇踢敲喊打泼浇吹晒憋呛醉酒梦初])"
    r"(?:睡醒|醒)(?:啦|了|过来啦|过来了)"
    r"|刚睁眼)"
)

# ---------------- 早安专用自检（拦截打卡问候套话与编造近况） ----------------

_Q_END = r"(?=[呀啊呢哦噢哇？?！!，,。;；~～\s]|$)"
_MORNING_TEMPLATE_RE = re.compile(
    r"(?:睡?醒(?:了(?:吗|么)|没醒|着吗|了?没(?:有)?" + _Q_END + r")"
    r"|起(?:床)?(?:了(?:吗|么)|没起(?:床)?|了?没(?:有)?" + _Q_END + r")"
    r"|起来(?:了(?:吗|么)|了?没(?:有)?" + _Q_END + r")"
    r"|吃(?:过|了)?(?:早饭|早餐|早点)(?:了)?(?:吗|么|没(?:有)?" + _Q_END + r")"
    r"|吃没吃(?:早饭|早餐|早点)"
    r"|(?:早饭|早餐|早点)吃(?:没吃|(?:过|了)?(?:吗|么|没(?:有)?" + _Q_END + r"))"
    r"|忙不忙|有空吗)"
)
_MORNING_FAKE_ACTIVITY_RE = re.compile(
    r"(?<![你您他她])(?:刚刚|刚才|刚)(?:去)?"
    r"(?:洗完澡|洗过澡|洗了个?澡|洗澡|洗完头|洗头|洗漱完|洗漱|洗完脸|洗脸|刷完牙|刷牙|化完妆|化妆|"
    r"吃完早饭|吃过早饭|吃早饭|吃完早餐|吃过早餐|吃早餐|吃完早点|吃过早点|"
    r"收拾完|出门|到公司|到学校|上班|下班|开完会|加班)"
)

# ---------------- 兜底短句池（均去打卡化、避同 4 字开头） ----------------

_GROUP_FALLBACKS: dict[str, tuple[str, ...]] = {
    "well_rested": (
        "大家早安，昨晚睡得挺饱，今天感觉精神不错",
        "早上好呀各位，难得睡了个饱觉，新的一天开始啦",
        "早呀大家，今天醒来神清气爽的，慢慢开启今天",
    ),
    "oversleep": (
        "大家早安，刚赖完床脑子还有点迷糊",
        "早呀各位，一不小心多睡了一会儿，刚缓过神",
        "早上好呀，刚爬起来还有点慢半拍，慢慢开机中",
    ),
    "groggy": (
        "大家早安，今天醒来还有点犯困，缓缓开机",
        "早呀各位，感觉眼睛还没完全睁开，先打声招呼",
        "早上好呀，还有点没缓过来，慢慢进入状态",
    ),
    "default": (
        "大家早安，新的一天开始啦",
        "早呀各位，刚醒过来先冒个泡",
        "早上好呀，祝大家今天都顺顺利利的",
        "早安啦各位，今天也要慢慢加油",
    ),
}

_PRIVATE_FALLBACKS: dict[str, tuple[str, ...]] = {
    "wronged": (
        "早安，刚醒还有点闷闷的，但还是想先跟你说一声",
        "早上好呀，醒来心里还有点小委屈，先来打声招呼",
        "早呀，刚睁眼还有点缓不过神，今天也好好聊吧",
    ),
    "afraid": (
        "早安，刚醒过来轻轻跟你说一声",
        "早上好呀，醒来第一下先过来跟你打个招呼",
        "早呀，新的一天开始了，轻轻冒个泡",
    ),
    "well_rested": (
        "早安呀，难得睡饱了一觉，今天感觉元气满满的",
        "早上好，一觉睡得很香，醒来心情都亮堂了不少",
        "早呀，今天醒来精神头特别足，新的一天开始啦",
    ),
    "oversleep": (
        "早安，刚赖完床起来，脑子还有点迷糊慢半拍",
        "早上好呀，一不小心多睡了一会儿，刚缓过神来",
        "早呀，刚磨蹭着醒过来，还有点发懵呢",
    ),
    "groggy": (
        "早安，刚醒还有点犯困，眼睛半睁着先来打声招呼",
        "早上好呀，今天有点没缓过来，迷迷糊糊慢慢开机中",
        "早呀，脑子还发沉呢，先把今天的早安送过来",
    ),
    "intimate": (
        "早安呀，刚醒过来迷迷糊糊的，第一声先说给你听",
        "早上好，刚睁眼还有点软乎乎的，今天也要开开心心的",
        "早呀，醒过来缓了一会儿，先过来跟你道个早",
        "刚醒呢，早安呀，感觉今天会是挺舒服的一天",
    ),
    "calm": (
        "早安呀，刚醒过来还有点迷糊，新的一天开始啦",
        "早上好，刚醒缓了缓神，先过来跟你打声招呼",
        "早呀，清早醒来心情还挺松弛的，祝今天顺顺利利",
        "刚醒过来，早安，新的一天慢慢开始吧",
    ),
}


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if out == out else default  # NaN 防护


def _dream_clarity_local(dream_state: dict[str, Any] | None, now_ts: float) -> str:
    """本地计算梦境清晰度（与 dreams.dream_clarity 保持同口径，不耦合外部模块导入）。"""
    if not isinstance(dream_state, dict):
        return ""
    if "has_dream" in dream_state and not dream_state.get("has_dream"):
        return ""
    if dream_state.get("shared"):
        return ""
    text = str(dream_state.get("text") or "").strip()
    if not text:
        return ""
    gen_ts = _safe_float(dream_state.get("generated_ts", 0.0), 0.0)
    exp_ts = _safe_float(dream_state.get("expires_ts", 0.0), 0.0)
    if exp_ts <= 0.0 or now_ts <= 0.0:
        return "vivid"
    if now_ts >= exp_ts:
        return "forgotten"
    ttl = max(1800.0, exp_ts - gen_ts) if gen_ts > 0.0 else 5.0 * 3600.0
    age = max(0.0, now_ts - gen_ts) if gen_ts > 0.0 else 0.0
    return "vivid" if age < ttl * 0.45 else "fading"


def evaluate_morning_window(
    now_dt: datetime,
    *,
    sleep_enabled: bool,
    sleep_info: dict[str, Any] | None,
    woke_ts: float = 0.0,
    wake_cycle_key: str = "",
    is_nap_wake: bool = False,
) -> dict[str, Any] | None:
    """判定当前是否处于自然早安有效窗口；不在窗口返回 None。"""
    if not isinstance(now_dt, datetime):
        return None
    now_ts = now_dt.timestamp()
    now_min = now_dt.hour * 60 + now_dt.minute

    if sleep_enabled:
        info = sleep_info if isinstance(sleep_info, dict) else {}
        if not info.get("enabled"):
            return None
        if (
            info.get("asleep")
            or info.get("chat_delayed")
            or (info.get("all_nighter") and info.get("in_base_sleep"))
            or info.get("all_nighter_debt")
            or info.get("catch_up_nap")
            or is_nap_wake
        ):
            return None
        wt = _safe_float(woke_ts, 0.0)
        if wt <= 0.0:
            return None
        elapsed = now_ts - wt
        if elapsed < -5.0 or elapsed > MORNING_WINDOW_HOURS * 3600.0:
            return None
        if now_min > MORNING_CUTOFF_MINUTE:
            return None
        cycle_key = str(wake_cycle_key or "").strip() or f"wake:{int(wt)}"
        return {
            "cycle_key": cycle_key,
            "window_start_ts": wt,
            "woke_ts": wt,
            "elapsed_minutes": max(0.0, elapsed / 60.0),
            "sleep_enabled": True,
        }

    # 关作息分支：06:00 <= 本地时钟 < 11:00，以 05:00 作为「今早起点」
    if not (NO_SLEEP_START_MINUTE <= now_min < NO_SLEEP_END_MINUTE):
        return None
    anchor_ts = now_dt.replace(
        hour=NO_SLEEP_CYCLE_ANCHOR_HOUR, minute=0, second=0, microsecond=0
    ).timestamp()
    return {
        "cycle_key": f"nosleep:{now_dt.strftime('%Y-%m-%d')}",
        "window_start_ts": anchor_ts,
        "woke_ts": 0.0,
        "elapsed_minutes": max(0.0, (now_ts - anchor_ts) / 60.0),
        "sleep_enabled": False,
    }


def hits_morning_greeting(text: str) -> bool:
    """按子句识别自然早安/刚醒表达，严格执行四重反例排除。"""
    t = str(text or "").strip()
    if not t:
        return False
    for raw_seg in _MORNING_CLAUSE_RE.findall(t):
        raw_seg = raw_seg.strip()
        if not raw_seg:
            continue
        # (b) 问号结尾直接排除
        if raw_seg.endswith(("?", "？")):
            continue
        # 元讨论 / 回顾说过早安直接排除
        if _MORNING_META_RE.search(raw_seg):
            continue
        # (d) 先剔除同形词与成语撞词
        seg = _MORNING_HOMOGRAPH_RE.sub("", raw_seg).strip()
        if not seg:
            continue
        # (b) 先于否定剔除检查疑问词、A-not-A（如“早不早”）与句尾疑问语气
        if _MORNING_Q_WORDS_RE.search(seg) or _MORNING_TAIL_Q_RE.search(seg):
            continue
        # (a) 否定与未醒剔除
        seg = _MORNING_NEG_RE.sub("", seg).strip()
        if not seg:
            continue
        # (c) 过去/未来/假设、条件/习惯与第三方主体排除
        if (
            _MORNING_PAST_FUTURE_IF_RE.search(raw_seg)
            or _MORNING_COND_OR_HABIT_RE.search(raw_seg)
            or _MORNING_THIRD_PARTY_RE.search(seg)
        ):
            continue
        if (
            _MORNING_EXPLICIT_RE.search(seg)
            or _MORNING_ZAO_PARTICLE_RE.search(seg)
            or _MORNING_BARE_ZAO_RE.match(seg)
            or _MORNING_WAKE_HIT_RE.search(seg)
        ):
            return True
    return False


def already_said_morning(
    rows: list[dict[str, Any]] | None,
    window_start_ts: float,
    *,
    roles: tuple[str, ...] = ("user", "bot"),
) -> bool:
    """检查自 window_start_ts 起，指定角色记录中是否已经道过早安。"""
    if not rows:
        return False
    start_ts = _safe_float(window_start_ts, 0.0)
    role_set = set(roles or ())
    if not role_set:
        return False
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("r") or "") not in role_set:
            continue
        raw_ts = row.get("ts")
        if raw_ts is None:
            continue
        ts = _safe_float(raw_ts, -1.0)
        if ts < start_ts:
            continue
        body = str(row.get("t") or "").strip()
        if body and hits_morning_greeting(body):
            return True
    return False


def build_proactive_direction(
    *,
    is_group: bool,
    mode: str,
    sleep_info: dict[str, Any] | None,
    woken_owner_count: int = 0,
    intimate: bool = False,
    fatigue: float = 0.0,
    dream_state: dict[str, Any] | None = None,
    now_ts: float = 0.0,
    part: str = "早上",
    adapt_fn: Callable[[str], str] | None = None,
) -> str:
    """生成鲜活贴合醒后状态且去打卡模板化的早安方向提示词（内部仅调一次 adapt_fn）。"""
    adapt = adapt_fn if callable(adapt_fn) else (lambda x: x)
    info = sleep_info if isinstance(sleep_info, dict) else {}
    part_str = str(part or "").strip() or "早上"
    fat = _safe_float(fatigue, 0.0)

    # 公开可见的醒后作息余韵（群聊与私聊共享脱敏口径）
    if info.get("well_rested"):
        wake_vibe = "昨晚睡得挺饱，醒来精神头很足、心情轻快"
    elif info.get("oversleep"):
        wake_vibe = "刚多睡了一会儿赖床起来，脑子还有点迷糊慢半拍"
    elif info.get("groggy"):
        wake_vibe = "昨晚熬得偏晚，醒来还有点犯困发懵、眼皮发沉"
    else:
        wake_vibe = "刚醒不久，带着一点早晨刚睁眼的松弛感"

    if is_group:
        # 群聊严格隔离隐私：绝不读取 dream_state / woken_owner_count / intimate 或任何私聊细节
        fat_hint = "，整个人还带一点轻微没缓过来的倦意" if (fat >= 70.0 and not info.get("well_rested")) else ""
        raw_group = (
            f"这次主动开口走「自然早安」这条线：现在是{part_str}，面向群里大家轻松自然道声早安。"
            f"你此刻的状态是{wake_vibe}{fat_hint}。"
            "用你平时在群里的口吻 1–2 句自然打个招呼、顺手分享一点刚醒的状态或开启今天即可；"
            "只面向群里大家说话，不要带入任何私人或私下细节；"
            "不要套「醒了吗 / 起没起 / 起床了吗 / 吃早饭没 / 忙不忙 / 有空吗」这类打卡问候模板，"
            "也不要编造具体的洗漱或出门行程。"
        )
        return adapt(raw_group)

    # 私聊分支：按情绪档位 + 亲昵度 + 醒后余韵 + 吵醒委屈 + 疲劳 + 可选梦境自然拼装
    cur_mode = str(mode or "calm").strip()
    if cur_mode == "wronged":
        tone_hint = "语气软软的、带着一点还没完全散掉的小委屈，但还是想先跟他说一声早安，别阴阳怪气也别逼问"
    elif cur_mode == "afraid":
        tone_hint = "语气轻柔、带着一点小心翼翼的试探和想确认他在的安心感，轻轻跟他说一声早安"
    elif intimate:
        tone_hint = "语气亲近自然、带一点刚醒的软乎乎和黏人感（保持日常亲近分寸）"
    else:
        tone_hint = "语气轻松自然、像刚醒顺手想到他就打一声招呼"

    try:
        woken_cnt = max(0, int(woken_owner_count or 0))
    except (TypeError, ValueError):
        woken_cnt = 0
    extra_notes: list[str] = []
    if woken_cnt >= 3:
        extra_notes.append(
            "半夜被他吵醒了好几次，醒来带着点小倦意和软软的小委屈，可以轻巧撒娇式带一句但别翻旧账发火"
        )
    elif woken_cnt >= 1:
        extra_notes.append("半夜被他吵醒过一两下，醒来还残留一点浅浅的迷糊感")
    if fat >= 70.0:
        extra_notes.append("此刻精力偏低、带一点轻微倦意，说话节奏放软放慢")
    state_desc = wake_vibe + ("；" + "；".join(extra_notes) if extra_notes else "")

    dream_hint = ""
    dream_tail = ""
    clarity = _dream_clarity_local(dream_state, _safe_float(now_ts, 0.0))
    if clarity in ("vivid", "fading") and isinstance(dream_state, dict):
        d_text = str(dream_state.get("text") or "").strip()
        d_label = str(dream_state.get("label") or "梦").strip() or "梦"
        fade_desc = "醒来还记得挺清" if clarity == "vivid" else "已经有点模糊、只记得大概画面"
        dream_hint = (
            f"另外，你昨晚做了个「{d_label}」（{fade_desc}），"
            "可以在道早安时顺嘴自然提一句这个梦（明确只是做的梦、千万别当成现实发生过的事，"
            "用你自己的话简短带过、别硬背原文、也别写成小作文）。"
        )
        # 梦境残片原文可能已经过代词适配，不重复走 adapt_fn，放在适配后的指令末尾
        dream_tail = f"梦境残片：{d_text}"

    raw_private = (
        f"这次主动开口走「自然早安」这条线：现在是{part_str}，这是新一天里的第一声问候。"
        f"你此刻的状态是{state_desc}；{tone_hint}。"
        f"{dream_hint}"
        "用你平时的口吻 1–2 句自然道声早安，像刚醒顺手分享一声此刻感受或开启今天；"
        "不要套「醒了吗 / 起没起 / 起床了吗 / 吃早饭没 / 忙不忙 / 有空吗」这类打卡问候模板，"
        "也不要编造具体的洗漱或吃饭行程。"
    )
    adapted = adapt(raw_private)
    return f"{adapted}\n{dream_tail}" if dream_tail else adapted


def check_morning_draft(text: str) -> str:
    """早安专用自检辅助：拦截打卡问候套话与编造洗漱/早饭/出门近况，通过返回空串。"""
    body = str(text or "").strip()
    if not body:
        return ""
    if _MORNING_TEMPLATE_RE.search(body):
        return "早安别套「醒了吗/起床没/吃早饭没/忙不忙」这类打卡问候模板"
    if _MORNING_FAKE_ACTIVITY_RE.search(body):
        return "早安别编造「刚洗完澡/刚吃早饭/刚出门」等未发生过的近况"
    return ""


def _dream_fallback_pool(dream_state: dict[str, Any]) -> tuple[str, ...]:
    raw_label = str(dream_state.get("label") or "").strip()
    if raw_label and raw_label.endswith("梦") and len(raw_label) <= 5:
        noun = raw_label
    elif "模糊" in raw_label:
        noun = "模糊的梦"
    else:
        noun = "奇怪的梦"
    return (
        f"早安呀，昨晚做了个{noun}，醒来脑子里还在转",
        f"早上好，刚醒还记得昨晚做了个{noun}，虽然只是梦但挺有意思的",
        f"早呀，昨晚梦里乱七八糟做了个{noun}，醒来趁没忘先跟你说一声",
        f"刚醒过来，早安，昨晚做了个{noun}，现在还迷迷糊糊记着一点",
    )


def pick_fallback(
    *,
    is_group: bool,
    mode: str = "calm",
    sleep_info: dict[str, Any] | None = None,
    intimate: bool = False,
    dream_state: dict[str, Any] | None = None,
    last_text: str = "",
) -> str:
    """按群聊/私聊与醒后状态挑选自然早安兜底短句，避开重复与同 4 字开头且过自检。"""
    info = sleep_info if isinstance(sleep_info, dict) else {}
    last = str(last_text or "").strip()

    def _valid(cand: str) -> bool:
        if not cand or check_morning_draft(cand):
            return False
        if last:
            if cand == last:
                return False
            if len(cand) >= 4 and len(last) >= 4 and cand[:4] == last[:4]:
                return False
        return True

    if is_group:
        if info.get("well_rested"):
            primary = list(_GROUP_FALLBACKS["well_rested"])
        elif info.get("oversleep"):
            primary = list(_GROUP_FALLBACKS["oversleep"])
        elif info.get("groggy"):
            primary = list(_GROUP_FALLBACKS["groggy"])
        else:
            primary = list(_GROUP_FALLBACKS["default"])
        backup = list(_GROUP_FALLBACKS["default"])
    else:
        cur_mode = str(mode or "calm").strip()
        has_valid_dream = bool(
            isinstance(dream_state, dict)
            and ("has_dream" not in dream_state or dream_state.get("has_dream"))
            and not dream_state.get("shared")
            and str(dream_state.get("text") or "").strip()
        )
        if has_valid_dream and isinstance(dream_state, dict):
            primary = list(_dream_fallback_pool(dream_state))
        elif cur_mode == "wronged":
            primary = list(_PRIVATE_FALLBACKS["wronged"])
        elif cur_mode == "afraid":
            primary = list(_PRIVATE_FALLBACKS["afraid"])
        elif info.get("well_rested"):
            primary = list(_PRIVATE_FALLBACKS["well_rested"])
        elif info.get("oversleep"):
            primary = list(_PRIVATE_FALLBACKS["oversleep"])
        elif info.get("groggy"):
            primary = list(_PRIVATE_FALLBACKS["groggy"])
        elif intimate:
            primary = list(_PRIVATE_FALLBACKS["intimate"])
        else:
            primary = list(_PRIVATE_FALLBACKS["calm"])
        backup = list(_PRIVATE_FALLBACKS["calm"])

    fresh = [x for x in primary if _valid(x)]
    if fresh:
        return random.choice(fresh)
    backup_fresh = [x for x in backup if _valid(x)]
    if backup_fresh:
        return random.choice(backup_fresh)
    safe = [x for x in primary + backup if x and not check_morning_draft(x)]
    return safe[0] if safe else "早安呀，新的一天开始啦"
