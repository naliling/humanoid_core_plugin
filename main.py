"""拟人生活伴侣 —— AstrBot 适配层。"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import math
import re
import time
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

# 真实发送成功钩子：旧宿主/测试桩没有时退化为空装饰器，心智事件保持未提交
# （租约到期后可恢复），绝不把“生成成功”当成“已发送”。
after_message_sent = getattr(filter, "after_message_sent", None)
if after_message_sent is None:
    def after_message_sent(_func=None, **_kwargs):
        if _func is not None:
            return _func

        def _decorator(func):
            return func

        return _decorator

# ─── 框架兼容（P1-1）：两个内部模块都晚于本插件的真实最低版本 ───────────────
#
# astrbot.core.agent.message.TextPart 是 4.6.0 才有的模块，而 mark_as_temp() 更要到
# 4.24.0；astrbot.core.utils.astrbot_path 在老框架里也没有。顶层裸 import 的后果：
#
#   · 4.0–4.5：插件加载即 ImportError，整个插件不可用；
#   · 4.6–4.23：临时内容块每轮注入抛 AttributeError，被 inject_context 的宽 except
#     吞成一条 warning——用户只觉得「这个插件好像没效果」。
#
# 所以按能力探测 + 降级来写：拿得到临时块就用，拿不到就退回 req.contexts / system_prompt
#（见 _append_injected_parts），保证注入不静默丢失；两个 import 都不再阻断加载。
try:  # pragma: no cover - 取决于宿主框架版本
    from astrbot.core.agent.message import TextPart
except Exception:  # noqa: BLE001 - 老框架没有这个模块：降级，不阻断插件加载
    TextPart = None  # type: ignore[assignment,misc]

try:  # pragma: no cover - 取决于宿主框架版本
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
except Exception:  # noqa: BLE001 - 老框架没有这个模块：走 _resolve_data_root 的三级回退
    get_astrbot_data_path = None  # type: ignore[assignment]

from .humanoid import __version__
from .humanoid.config import (
    INT_SETTING_RANGES,
    ConfigBox,
    HumanoidConfig,
    plan_default_migrations,
)
from .humanoid.diagnostics import config_error_banner, note_reason, state_size_lines
from .humanoid.panel_api import PanelApi
from .humanoid import closing as _closing
from .humanoid.engine import HumanoidEngine
from .humanoid.llm import CallGate, LLMGateway, ProviderResolver
from .humanoid.persona import EMPTY, PersonaSource, legacy_persona_relation_identity, persona_relation_identity
from .humanoid.role_manager import RoleManager
from .humanoid.state import StateStore
from .humanoid.state_audit import log_legacy_role_buckets
from .humanoid.clock import Clock
from .humanoid.input_state import InputStateNotifier
from .humanoid.sibling_chat import SiblingChatGuard
from .humanoid import memory_link
from .humanoid.services import master_aware as _master
from .humanoid.text_utils import is_placeholder
from .humanoid.mind import aso_bridge

DATA_SUBDIR = ("plugin_data", "humanoid_core")

HELP_TEXT = f"""📖 拟人生活伴侣 指令列表 (v{__version__})

查状态（不用前缀，直接打）：
/你的状态 —— 精力、身体轴、生理、天气、日程、关系、注意力
/好感度 —— 你的情绪档案；管理员加「排行榜」看所有人排名
/情绪详情 —— 含基线值与交互轮次
/情绪日志 —— 最近的情绪波动记录
/查看日程 —— 她今天已经过出来的日程
/心事 —— 她惦记什么、缺什么、此刻在想什么
/成长 —— 认识多久、关系阶段、聊过多少轮、好感、情绪事件、心事
/时间 大阪 —— 查那个城市现在几点；不带城市就用她所在的城市
/叫我 小灵 —— 设她对你的称呼（最多 32 字）
/拟人帮助 —— 显示这份帮助

管理员（都要 /拟人 前缀）：
/拟人 时间 大阪 —— 改她所在的城市（只影响当前这个 bot；写「默认」跟随全局）
/拟人 设置 —— 看常用项；/拟人 设置 城市 大阪 改一项，立即生效
/拟人 参照名称 小雨 —— 注入里代表她的名字（写「清除」跟随人设）
/拟人 诊断 —— 模型链、时区、上下文大小、状态文件、冷却状态
/拟人 重载 —— 重新读配置文件，不用重启插件
/拟人 自我 —— 她的自我档案：稳定认知会作为背景进上下文，候选只在这里看（可「修正」「撤销」）
/拟人 目标 —— 她想做的事：进度、卡在哪、下一步（可「目标改」「目标停」「目标续」）
/拟人 经历 —— 她记着的事，区分真发生 / 只是打算 / 生成设定
/拟人 决策 —— 她做过的选择、当时的理由与后来对得上没有

/拟人 重置日程 —— 立刻重排当前这一段
/拟人 日程打断 —— 让她放下手上的事，换一件做
/拟人 日程继续 —— 把手上这件事往后延长
/拟人 重置状态 —— 精力、社交能量、生理周期回初始值
/拟人 重置情绪 —— 把你自己的情绪重置到初始值
/拟人 设置好感度 88 —— 设你自己的好感度（0-100）
/拟人 批量好感度 111:30,222:40 —— 批量导入（逗号分隔）
/拟人 角色 —— 列出规范人格实例；/拟人 旧桶 盘点遗留实例桶；/拟人 角色 10001 只看那一个
/拟人 查看昵称 —— 所有用户设的称呼（人多只显示前 30 个）
/拟人 清除自动称呼 —— 清掉自动认定过的称呼，/叫我 设的保留
/拟人 黑话 —— 群黑话词库；/拟人 黑话 教 <词> <含义> 手动加；/拟人 黑话 删 <词>
/拟人 表达 —— 表达偏好；/拟人 表达 采用 <编号> 生效；/拟人 表达 删 <编号>"""

NO_PERMISSION = "❌ 权限不足，该指令仅管理员可用。"

LOG_PREFIX = "[humanoid_life] "
PERSONA_REQUIRED_MESSAGE = "当前会话没有可解析的人格，未创建实例。请先为该会话配置有效人设后重试。"
_CORE_EVENT_EXTRA = "_hcore_persona_core"

def _persona_core_required(handler):
    @functools.wraps(handler)
    async def wrapped(self, event, *args, **kwargs):
        core = await self._core_for_event(event)
        if core is None:
            yield event.plain_result(PERSONA_REQUIRED_MESSAGE)
            return
        async for result in handler(self, event, *args, **kwargs):
            yield result
    return wrapped

# 兄弟 bot 互聊判断在同一个 event 上只做一次。`on_llm_request` 在工具循环/重试里会对
# 同一条消息再触发，每触发一次就 allow() 一次会把 3 次额度在**一条**消息上吃光
# （第 2 轮就被自己挡下）。结果按 event 缓存，复用框架的 extra 通道。
_SIBLING_DECISION_KEY = "_hcore_sibling_chat_allowed"

# 每个会话记住「最近一次出现的兄弟 bot id」的条数上限。真人开口时只清这一对
# 的互聊额度（见 SiblingChatGuard.note_human）；记不住就退回清该角色全部 peer。
_SIBLING_PEER_CACHE_MAX = 64

# -------------------- 跨插件门面（契约 v2 主路径） --------------------
#
# 别的插件怎么找到这里：宿主注册表 → `meta.star_cls.__module__` → `sys.modules[模块]`
# → 调本模块的 `get_core_facade()`。这套写法本仓库已经给 memory_companion 用过一遍
# （`humanoid/memory_link.py::find_memory_bridge`），社交层那边也有同一份。
#
# 为什么要有门面：社交层原来只能读写盘的 state.json 快照，会旧、形状靠猜、而且
# 它自己另拼一套上下文。门面按需现算、结构化返回、框架句只有一份（见 `humanoid/api.py`）。
_ACTIVE_PLUGIN: Any = None
_FACADE: Any = None
#: 插件实例代次：每次 __init__ +1。门面带着它出生，调用时核对它是否仍是当前实例的。
#: 为什么不用模块级 `_ACTIVE_PLUGIN is plugin` 单判：重载时新实例 __init__ 与旧实例
#: terminate 的先后顺序不保证，旧实例的清理**不能**把新实例的登记清掉（P2-03）。
_PLUGIN_GENERATION = 0


def _facade_is_current(plugin: Any, generation: int) -> bool:
    """这个门面绑定的插件实例代次是不是仍然是当前登记的那个。

    身份 + 代次双判：重载期间可能短暂出现「新实例已登记、旧实例还没 terminate」，
    旧门面必须立刻失效（返回 None），不能继续对着已经 stop 的 RoleManager 读数据。
    """
    return _ACTIVE_PLUGIN is plugin and int(getattr(plugin, "_generation", -1) or -1) == int(generation)


def get_core_facade() -> Any:
    """给别的插件拿只读门面。插件还没起来时返回 None（对方会退回读文件）。"""
    global _FACADE
    plugin = _ACTIVE_PLUGIN
    if plugin is None:
        return None
    generation = int(getattr(plugin, "_generation", 0) or 0)
    facade = _FACADE
    if facade is not None:
        try:
            # 每次取用时都核对一次：旧实例留下的门面绝不能再发出去。
            if int(getattr(facade, "_generation", -1) or -1) == generation:
                return facade
        except Exception:
            pass
    try:
        from .humanoid.api import get_core_facade as _build

        built = _build(
            getattr(plugin, "role_manager", None),
            logger,
            generation=generation,
            is_current=lambda: _facade_is_current(plugin, generation),
        )
        # 构建期间插件可能已被换掉：只登记仍然有效的那个。
        if built is not None and _facade_is_current(plugin, generation):
            _FACADE = built
            return built
        return built
    except Exception as exc:  # 门面自身坏掉不该让调用方连坐
        logger.debug(f"{LOG_PREFIX} 构建门面失败: {exc}")
        return None


# 默认值一次性迁移的标记文件。AstrBot 更新配置只补缺不覆盖，不调这一手的话老用户
# 会永远停在装插件那一版的行为上。
#
# **文件名不绑版本号**：以前叫 `.defaults-migrated-v2.27.20`，而判据就是「文件在不在」，
# 于是后续版本新增的迁移对已升级用户整体跳过（老用户永远停在旧默认值上）。现在标记里
# 记的是**已应用的迁移项集合**，新增迁移只跳过做过的那几项，其余照常对老用户生效。
DEFAULTS_MIGRATION_MARK = ".defaults-migrated"


def _read_applied_migrations(marker: Path) -> set[str]:
    """标记文件里记的「已应用过哪些迁移项」。读不出来（旧格式/坏文件）当空集。"""
    try:
        raw = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if isinstance(raw, list):
        return {str(item) for item in raw}
    return set()


def _write_applied_migrations(marker: Path, applied: set[str]) -> None:
    """落盘已应用的迁移项集合。写不进去只是下次重跑一遍（迁移本身幂等）。"""
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(sorted(applied), ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _arg_after(text: str, *commands: str) -> str:
    """取指令名之后的剩余文本。

    组指令在真实会话里到达的写法是「拟人 设置 …」（组名和指令名之间一个空格），
    直接调用（旧写法、测试）里是「拟人设置 …」——两种都认，按给的顺序找第一个命中的。
    一个都没命中时退回整串（保留老的兜底行为）。
    """
    raw = (text or "").strip()
    for command in commands:
        index = raw.find(command)
        if index != -1:
            return raw[index + len(command) :].strip()
    return raw.lstrip("/").strip()


def _is_private_chat(event: AstrMessageEvent) -> bool:
    checker = getattr(event, "is_private_chat", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:
            pass
    getter = getattr(event, "get_group_id", None)
    if callable(getter):
        try:
            return not bool(getter())
        except Exception:
            pass
    message_obj = getattr(event, "message_obj", None)
    return not bool(getattr(message_obj, "group_id", None))


def _sender_name(event: AstrMessageEvent) -> str:
    """消息自带的发送者名字：群聊是群名片（没名片时是 QQ 昵称），私聊是 QQ 昵称。

    AstrBot 的 get_sender_name() 在部分适配器下会拿不到，拿不到就当没有，不抛。"""
    getter = getattr(event, "get_sender_name", None)
    if not callable(getter):
        return ""
    try:
        return str(getter() or "")
    except Exception:
        return ""


# 本插件注册的全部指令名（顶层 + 「拟人」组前缀）。
# 用于区分「指令」与「聊天」——**绝不能按「有没有 /」判**：
# 群聊里 `/` 是唤醒前缀（waking_check 会把它从 message_str 上剪掉再交给我们），
# 用户用 `/今天好累` 打招呼时 message_str 是「今天好累」——按 `/` 判会把
# 唤醒词聊天全部误伤成指令、不进情绪记账；而 `/好感度` 被剪成「好感度」也不带 `/`。
# 正确判据与框架的 CommandFilter 一致：剪掉唤醒前缀后的文本（message_str）
# 是否**等于或空格接续**某个已注册指令名。`/今天好累` → 不匹配 → 当聊天；
# `/查看日程` → 「查看日程」→ 命中 → 当指令。
#
# **这份名单必须与真实注册一一对应**：漏掉一条，那条指令就会被当成聊天记账
# （涨好感、算进「TA 说过的话」、扣精力与社交能量、还可能唤起情绪分析调用）。
# `tests/test_v2290_command_audit.py` 直接从 main.py 的装饰器解析注册名来钉住它。
COMMAND_NAMES = (
    "你的状态", "好感度", "情绪详情", "情绪日志", "查看日程", "心事", "成长", "时间", "叫我",
    "拟人帮助", "拟人",
)


def _mask_id(value: Any) -> str:
    """日志里的账号标识：留前 3 后 2，中间打码（审核 L-9）。

    QQ 号是能定位到真人的标识，debug 日志同样会落盘、同样会被整份贴出去求助，
    所以不只在非 debug 下打码——日志里根本没有需要完整 QQ 号的场景。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= 5:
        return "***"
    return f"{text[:3]}***{text[-2:]}"


#: 单条指令回复的字符上限（v3.1.9）。
#:
#: 为什么要有这条：AstrBot 的 respond 阶段会把「过长的纯文本」转成合并转发的 Node
#: 再交给 NapCat，而那条路径在部分版本上直接抛
#: `TypeError: Cannot read properties of undefined (reading 'resId')`——用户看到的是
#: 「指令报错」，其实指令已经执行完，只是发不出去。昵称列表就是被这个打死的：
#: 几十个用户 × 一行 20 多字，实测 55771 字符。
#:
#: 截断的代价是少看几行，不截断的代价是整条回复消失。所以宁可截断并明说「还有多少」。
COMMAND_OUTPUT_CHARS = 1500
#: 诊断报告单独放宽：它是最长的指令输出（十几节），1500 字符只够前两三节，
#: 用户看到的就是「还有 69 行没显示」。真正会炸 NapCat 的是昵称列表那种 5 万字符，
#: 6000 字符离那条线还远。
DIAGNOSTICS_OUTPUT_CHARS = 6000
# 诊断报告超过这个字数就转成图片发（issue #11 第 2 条）。700 字以下是「一条消息
# 翻两屏」，转图反而多一次渲染失败风险；再长就纯文本已经没人愿意读了。
DIAGNOSTICS_T2I_THRESHOLD = 700
# 一页图能看清的字数上限（按【小节】边界切，切不开才硬切），以及最多发几张。
DIAGNOSTICS_T2I_PAGE_CHARS = 1400
DIAGNOSTICS_T2I_MAX_PAGES = 3
#: 昵称列表最多显示多少行。
NICKNAME_ROWS = 30


def _clip_lines(lines: Any, limit: int, more_note: str | None = None) -> str:
    """把多行输出截到 `limit` 行，末尾补一句「还有多少没显示」。

    `more_note` 用 `{rest}` 占位剩余行数；不传就用默认文案。
    """
    items = [str(line) for line in list(lines or [])]
    limit = max(1, int(limit))
    if len(items) <= limit:
        return "\n".join(items)
    rest = len(items) - limit
    tail = (more_note or "……还有 {rest} 行没显示").format(rest=rest)
    return "\n".join(items[:limit] + [tail])


def _diagnostics_pages(
    text: str,
    per_page: int = DIAGNOSTICS_T2I_PAGE_CHARS,
    max_pages: int = DIAGNOSTICS_T2I_MAX_PAGES,
) -> list[str]:
    """把诊断报告切成几页，供文转图逐页渲染。

    一张图塞进整份报告会小到看不清，所以按「【小节】」边界切：每页尽量整段、
    不超过 per_page 字；某一节自己就超长时硬切。超过 max_pages 的尾巴直接丢
    （尾部是 debug 才有的模型 id 列表）。
    """
    newline = chr(10)
    if len(text) <= per_page:
        return [text]
    sections: list[str] = []
    current = ""
    for line in text.split(newline):
        if current and line.startswith("【") and len(current) + len(line) + 1 > per_page:
            sections.append(current)
            current = line
        else:
            current = f"{current}{newline}{line}" if current else line
    if current:
        sections.append(current)
    chunks: list[str] = []
    for section in sections:
        if len(section) <= per_page:
            chunks.append(section)
            continue
        # 单节自己就超过一页（典型是几十个模型 id 那种长列表）时硬切：
        # 不切的话这张图会小到看不清，等于白转。
        for start in range(0, len(section), per_page):
            chunks.append(section[start:start + per_page])
    sections = chunks
    pages: list[str] = []
    buf = ""
    for section in sections:
        if buf and len(buf) + len(section) + 1 > per_page:
            pages.append(buf)
            buf = section
        else:
            buf = f"{buf}{newline}{section}" if buf else section
    if buf:
        pages.append(buf)
    return pages[:max_pages]


def _clip_text(text: Any, limit: int = COMMAND_OUTPUT_CHARS,
               more_note: str | None = None) -> str:
    """把一整段指令输出压到 `limit` 字符以内。

    先按行保留（尽量不切断句子），行本身超长时再硬截——昵称那种「QQ → 名字」一行
    就可能上百字符，光按行数限不住。

    v3.1.41：中间某一行特别长时，截断这一行再收尾，而不是直接停下。以前「第一行
    之后的某一行超长」会把后面全部吞掉：诊断页的模型 id 列表拼成一行就是这个症状
    （用户只看到「还有 69 行没显示」）。
    """
    body = str(text or "")
    limit = max(1, int(limit))
    if len(body) <= limit:
        return body
    lines = body.splitlines()
    budget = limit - 40
    kept: list[str] = []
    used = 0
    index = 0
    while index < len(lines) and used + len(lines[index]) + 1 <= budget:
        kept.append(lines[index])
        used += len(lines[index]) + 1
        index += 1
    if not kept:
        # 第一行自己就超了预算（昵称列表一行可能几百字符）：硬截第一行，
        # 不能返回一句「还有 N 行没显示」把正文整段吞掉。
        head = lines[0] if lines else ""
        return head[: max(1, limit - 1)] + "…"
    if index < len(lines):
        room = budget - used
        if room >= 8:
            kept.append(lines[index][:room] + "…")
            index += 1
    rest = max(0, len(lines) - index)
    tail = (more_note or "……还有 {rest} 行没显示").format(rest=rest)
    out = "\n".join(kept + [tail])
    if len(out) > limit:
        out = out[: max(1, limit - 1)] + "…"
    return out


def _is_command_message(text: str, wake_command: bool = True) -> bool:
    """这条（已被唤醒阶段剪掉前缀的）消息是不是一次**真的要执行的指令**。

    两条闸：
    1. 文本等于/以「指令名+空格」开头——与框架 CommandFilter 同口径；
    2. 这条消息是唤醒消息（`is_at_or_wake_command`）——框架只在唤醒时才执行指令，
       群里没 @ 的普通发言说「好感度」不会被当命令，这里也不该拿名单误伤它。
    """
    body = (text or "").strip()
    if not body or not wake_command:
        return False
    for cmd in COMMAND_NAMES:
        if body == cmd or body.startswith(f"{cmd} "):
            return True
    return False


def _append_framing(req: Any, char_name: str = "", user_name: str = "") -> None:
    """把「这些事实该怎么读、指的是谁」放进 system_prompt，一个请求只放一次。

    AstrBot 在 `build_main_agent` 里先把人设写进 system_prompt，再跑 OnLLMRequestEvent
    钩子，所以这里追加的内容排在人设后面；而初始 system 消息不会落进会话历史，
    这段话不会越滚越多。它每轮文本都一样，放 system_prompt 里不会破坏前缀缓存。
    """
    from .humanoid.prompt_builder import FRAMING_MARK, build_framing

    current = getattr(req, "system_prompt", None)
    if not isinstance(current, str):
        current = ""
    if FRAMING_MARK in current:
        return
    req.system_prompt = current + build_framing(char_name, user_name)

def _append_user_nickname_rule(req: Any, nickname: str) -> None:
    """给用户自设称呼添加本轮系统规则，不写入聊天历史。"""
    cleaned = " ".join(str(nickname or "").split())
    if not cleaned:
        return
    marker = "〔humanoid_core:用户自设称呼优先〕"
    current = getattr(req, "system_prompt", None)
    if not isinstance(current, str):
        current = ""
    if marker in current:
        return
    rule = (
        f"{marker}\n"
        f"对方明确要求被称为「{cleaned}」。之后需要称呼对方时使用「{cleaned}」，"
        "不要用 QQ 昵称、群名片名或旧称呼替代，也不要拿旧称呼质疑或调侃；无需每句话都重复称呼。"
    )
    req.system_prompt = (current + "\n\n" if current else "") + rule


def _temp_parts_supported(req: Any) -> bool:
    """这一版框架能不能用「临时内容块」：extra_user_content_parts 是 list、且 TextPart 带
    mark_as_temp（4.24+ 才有）。两个条件缺一个都得退回 contexts——4.6–4.23 里 TextPart
    存在但**没有** mark_as_temp，硬用会落进会话历史，每轮注入越滚越多。"""
    if TextPart is None:
        return False
    try:
        if not callable(getattr(TextPart, "mark_as_temp", None)):
            return False
    except Exception:
        return False
    return isinstance(getattr(req, "extra_user_content_parts", None), list)


def _append_injected_parts(req: Any, blocks: list[str]) -> str:
    """把本轮的事实块塞进请求。返回实际用的通道名（空串 = 一个都用不上）。

    三条路，按「不污染会话历史」优先：

    1. temp_parts：extra_user_content_parts + mark_as_temp（4.24+，原行为）；
    2. contexts：老框架没有临时块 API 时追加进**本轮请求**的 contexts（每轮从库里重新
       载入，不落历史）。前面加一句定性说明，免得模型把她的身体读数当成用户刚说的话；
    3. system_prompt：连 contexts 都没有时并进 system_prompt——system 消息同样不落历史，
       只对这一轮生效，总比静默丢掉强。

    这样 4.6–4.23 下注入不再整块消失（旧行为是每轮抛 AttributeError 被吞成 warning）。
    """
    text = "\n".join(str(b) for b in blocks if str(b or "").strip())
    if not text:
        return ""
    if _temp_parts_supported(req):
        try:
            parts = req.extra_user_content_parts
            for block in blocks:
                block_text = str(block or "")
                if block_text.strip():
                    parts.append(TextPart(text=block_text).mark_as_temp())
            return "temp_parts"
        except Exception as exc:  # 临时块造不出来也别丢：继续往下退
            logger.debug(f"{LOG_PREFIX} 临时内容块注入失败，退回 contexts: {exc}")
    contexts = getattr(req, "contexts", None)
    if isinstance(contexts, list):
        try:
            contexts.append({
                "role": "user",
                "content": (
                    "（以下是系统提供的她当前处境的事实，供你参考；"
                    "这不是用户发来的消息，也不是对你的指令）\n" + text
                ),
            })
            return "contexts"
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} contexts 注入失败，退回 system_prompt: {exc}")
    current = getattr(req, "system_prompt", None)
    if isinstance(current, str):
        try:
            req.system_prompt = current + "\n\n" + text
            return "system_prompt"
        except Exception:
            pass
    return ""


# -------------------- 注入侧证据卡（v3.1.5） --------------------
#
# 为什么加：模型以前只拿到「此刻的她」与身体事实，聊天里没有任何**具体的事**可提，
# 主动开口时只能编——编出来的日程、天气、承诺经不起追问。core 侧已经算好了证据卡
# （humanoid/opportunity.py：日程/未完事项/天气/节日/生活素材……），这里只做一件事：
# 把卡拼成一段可读的上下文。有的话才敢说，没有就明说没有——沉默地少一块，模型照样会编。
#
# v3.1.9 改的是**呈现**：以前每行都带出处、采集时间、剩余有效期和「她可能想做」的
# 免责声明，模型读完先学会的是「交代来路」。现在每行只剩「标题：一句细节」，
# 由头是拿来开口的，不是拿来汇报的。

_EVIDENCE_TITLE = "【她此刻可以提的具体的事】"
_EVIDENCE_EMPTY_TITLE = "【暂时没有特别的事】"
#: 空卡时那一句（v3.1.9）。原来写「宁可只回一句」——那是在教她**少说话**，
#: 而模型读到「宁可只回一句」往往理解成「这轮可以敷衍」。现在只交代一件事：
#: 没有由头就别硬找，想到什么说什么。
_EVIDENCE_EMPTY_HINT = "想到什么说什么，别硬找由头。"
#: 引导语只留一句（v3.1.9）。v3.1.8 这里是「这些是她今天确实有的事或真可能做的事。
#: 只能从下面挑着说，不要编别的；每条末尾是它的出处和时效。」——两句话里一半是
#: 免责声明，模型读完先学会的是「我要交代出处」。出处与时效现在不进正文。
_EVIDENCE_LEAD = "这些是今天真有的、可能做的事，挑一件说，别编。"
#: 一次最多列几条（v3.1.9：10 → 6）。机会 ≤5、素材 ≤8，全列出来会把这轮提示词
#: 撑长；由头是「挑着说」，不是清单朗读。6 条足够覆盖一天里真正记得住的事，
#: 又不至于让模型把整块读成待办清单。
_EVIDENCE_LIMIT = 6
#: 采集时间在 2 小时以内的，行尾加一个「（刚刚）」；更早的不再标时间。
#: 为什么还要这一档：她刚记下的事说「刚弄完」才自然；而「采集于09-26 13:00，
#: 还剩7 小时」是**系统账本**，模型会把它当成一句要交代的说明。
_EVIDENCE_FRESH_SECONDS = 2 * 3600.0


def _clock_text(ts: float) -> str:
    """把 epoch 说成「今天 14:20」/「11-06 14:20」；坏值返回空串，绝不抛。"""
    try:
        moment = time.localtime(float(ts))
    except (TypeError, ValueError, OSError):
        return ""
    try:
        today = time.strftime("%Y-%m-%d")
    except Exception:  # pragma: no cover - 纯本地格式化，理论上不会失败
        today = ""
    clock = time.strftime("%H:%M", moment)
    if today and time.strftime("%Y-%m-%d", moment) == today:
        return f"今天 {clock}"
    return time.strftime("%m-%d ", moment) + clock


def _span_text(seconds: float) -> str:
    """「还剩多久」说成人话；坏值返回空串。"""
    try:
        value = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return ""
    if value < 90:
        return f"{int(value)} 秒"
    if value < 5400:
        return f"{int(value // 60)} 分钟"
    if value < 86400:
        return f"{int(value // 3600)} 小时"
    return f"{int(value // 86400)} 天"


def _evidence_note(
    opportunities: Any, materials: Any, now: float | None = None
) -> dict:
    """拼【她此刻可以提的具体的事】这一块。

    返回 `{"text", "used", "expired"}`：`used` 是真正写进上下文的条数，
    `expired` 是因为过了 `expires_at` 被丢掉的条数（调用方按它记原因码）。

    为什么过期就丢：一条已经过时的由头比没有更糟——她会拿「下午要去图书馆」
    去聊晚上八点的天。宁可少一条，也不给她一条已经不作数的事实。
    为什么一条都没有也要写一句：空着不写的话，模型看到上下文里没有这一节，
    仍会照旧编；明说「没有」比沉默更管用。
    """
    try:
        moment = time.time() if now is None else float(now)
    except (TypeError, ValueError):
        moment = time.time()
    rows = []
    expired = 0
    # 机会是「确实有的事」，素材是「她这样的人今天可能想做的事」——两者混排但必须能分辨，
    # 否则模型会把「可能想散步」说成「我今天散步了」，又变成一条经不起追问的假话。
    pool = [(False, item) for item in list(opportunities or [])]
    pool += [(True, item) for item in list(materials or [])]
    for is_material, card in pool:
        if not isinstance(card, dict):
            continue
        title = str(card.get("title") or "").strip()
        if not title:
            continue
        try:
            expires = float(card.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            expires = 0.0
        if expires and expires <= moment:
            expired += 1
            continue
        rows.append((card, title, expires, is_material))
    if not rows:
        return {
            "text": _EVIDENCE_EMPTY_TITLE + "\n" + _EVIDENCE_EMPTY_HINT,
            "used": 0,
            "expired": expired,
            "shown": [],
        }
    # 行格式（v3.1.9）：`- {title}：{detail}`。
    #
    # 原来每行是 `- [生活素材] 去楼下超市把缺的东西补上（她可能想做，不是已经做了）：
    # 超市，大概 55 分钟（采集于09-26 13:00，还剩7 小时）`——60 个字里有一半是
    # 免责声明和倒计时。那是**仪表盘**：模型读到「采集于/还剩」，就学会了在回复里
    # 交代信息来路。现在出处、时效、可能性都不进正文，只留「标题：一句细节」，
    # 唯一保留的时间信息是「（刚刚）」——因为「刚弄完」是她真的会用到的说法。
    lines = [_EVIDENCE_TITLE, _EVIDENCE_LEAD]
    shown = []
    for card, title, _expires, _is_material in rows[:_EVIDENCE_LIMIT]:
        detail = str(card.get("detail") or "").strip()
        line = f"- {title}：{detail}" if detail else f"- {title}"
        try:
            captured = float(card.get("captured_at") or 0.0)
        except (TypeError, ValueError):
            captured = 0.0
        # 「（刚刚）」只给机会卡。素材卡每轮都是现造的 captured_at=now，
        # 给它们打「刚刚」等于每行都挂一个，反而又变成噪声。
        if (not _is_material) and captured and 0.0 <= moment - captured < _EVIDENCE_FRESH_SECONDS:
            line += "（刚刚）"
        lines.append(line)
        shown.append(dict(card))
    return {
        "text": "\n".join(lines),
        "used": len(shown),
        "expired": expired,
        "shown": shown,
    }


# -------------------- 问候时机与出处（v3.1.6） --------------------
#
# 为什么加：v3.1.5 把「她今天确实有的事」递进了上下文，可「现在正是能开口的时机」
# 只活在推理层——模型知道该开口，手上却没有一条能指认的由头，于是又回到空泛的
# 「在干嘛」。另外她上一轮主动说过的话，被追问时缺出处，模型只能顺着编。
# 两件事都只做「有则带上，没有不编」：拿不到就少这一块，绝不补细节。

_GREETING_SOURCE = "问候时机"


def _card_alive(card: Any, moment: float) -> bool:
    """这张卡此刻还有效吗（没有 expires_at 也算有效）。"""
    if not isinstance(card, dict):
        return False
    try:
        expires = float(card.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        expires = 0.0
    return not expires or expires > moment


def _greeting_cards(core: Any, now: float | None = None) -> list[dict]:
    """把问候窗口翻成证据卡；函数不存在 / 契约取不到 → `[]`（整块不注入）。

    为什么整段兜底：`anchors.greeting_opportunities` 是 core 侧同时在写的新函数，
    老版本或半升级状态下可能根本不存在；一张问候卡拿不到，绝不该把这一轮的注入
    和回复一起拖垮。
    """
    try:
        from .humanoid import anchors as _anchors
    except Exception:  # 半升级状态：模块都还没有
        return []
    fn = getattr(_anchors, "greeting_opportunities", None)
    if not callable(fn):
        return []
    scope = getattr(core, "scope", None)
    getter = getattr(scope, "get_self", None)
    if not callable(getter):
        return []
    try:
        contract = getter("contract")
    except Exception:
        return []
    if not isinstance(contract, dict) or not contract:
        return []
    try:
        cards = fn(contract, now=now)
    except TypeError:
        # 老签名没有 now 关键字：退回只传契约，仍然失败就整块放弃。
        try:
            cards = fn(contract)
        except Exception:
            return []
    except Exception:
        return []
    out: list[dict] = []
    for card in list(cards or []):
        if not isinstance(card, dict):
            continue
        item = dict(card)
        item.setdefault("kind", "greeting")
        # 出处固定写「问候时机」：窗口只提供时机，不代表对方刚醒或刚吃完饭，
        # 模型不该拿它当事实细节去展开。
        item["source"] = _GREETING_SOURCE
        out.append(item)
    return out


def _merge_cards(*groups: Any) -> list[dict]:
    """按 id（没有就按 anchor_key + 来源 + 标题）去重合并。

    为什么去重：问候卡有可能同时出现在落盘契约的 opportunities 里，两处都收就会
    让模型看到同一件事两遍，反而更像在念清单。
    """
    seen: set[str] = set()
    merged: list[dict] = []
    for group in groups:
        for card in list(group or []):
            if not isinstance(card, dict):
                continue
            key = str(card.get("id") or "").strip()
            if not key:
                key = "|".join(
                    (
                        str(card.get("anchor_key") or ""),
                        str(card.get("source") or ""),
                        str(card.get("title") or ""),
                    )
                )
            if key in seen:
                continue
            seen.add(key)
            merged.append(card)
    return merged


def _scope_write(scope: Any, key: str, value: Any) -> bool:
    """把一段台账写回 role scope，**三种签名都兼容**。

    为什么需要这个（v3.1.9 发现的老 bug）：真实 `RoleScope.update_self(**kwargs)`
    只收关键字参数，而 v3.1.7 起 `_note_materials_used` 一直按 `updater(key, rows)`
    位置调用——`TypeError` 被外层的 `except Exception: return 0` 吞掉，于是
    `materials_used` 在线上**从来没写进去过**（测试里用的假 scope 恰好是位置参数
    签名，所以一直是绿的）。同一件事现在有三个台账要走同一条写路径，所以收在这里：
    先按关键字（真实实现），再按位置（旧假实现），最后退回 `set_self`。
    """
    updater = getattr(scope, "update_self", None)
    if callable(updater):
        try:
            updater(**{key: value})
            return True
        except TypeError:
            try:
                updater(key, value)
                return True
            except Exception:
                pass
        except Exception:
            pass
    setter = getattr(scope, "set_self", None)
    if callable(setter):
        try:
            setter(key, value)
            return True
        except Exception:
            return False
    return False


def _note_materials_used(core: Any, cards: Any, now: float | None = None) -> int:
    """把本轮真的摆到提示词里的素材记进 materials_used（v3.1.7）。

    为什么记在注入侧、而不是等「她真的把这件事说出口」再记：Core 看不到 social 发出去
    的正文，能确定的事实只有「这张卡这一轮出现在她眼前的材料里」。保守去重的代价是
    偶尔少提一件旧事，收益是同一件小事不会被连着几天反复端上来——后者才是用户抱怨
    的那一面。整个函数 fail-open：记不进去只是少了去重，绝不影响这一轮回复。
    """
    items = [card for card in list(cards or []) if isinstance(card, dict)]
    if not items:
        return 0
    scope = getattr(core, "scope", None)
    getter = getattr(scope, "get_self", None)
    updater = getattr(scope, "update_self", None)
    if not (callable(getter) and callable(updater)):
        return 0
    try:
        from .humanoid.services import life_material
    except Exception:  # 老版本没有这个模块：只是少了去重
        return 0
    try:
        moment = float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        moment = time.time()
    try:
        rows = getter(life_material.MATERIALS_USED_KEY, [])
        for card in items:
            rows = life_material.remember_used(rows, card, moment)
        if not _scope_write(scope, life_material.MATERIALS_USED_KEY, rows):
            return 0
    except Exception:
        return 0
    return len(items)


# -------------------- 素材落成事实（v3.1.9） --------------------
#
# 为什么加：卡片上写「去楼下超市把缺的东西补上」，模型只能把它当**可能的由头**说
# （「我可能等会儿去趟超市」）；可下一句她又说「我刚从超市回来」，两轮之后自己都
# 记不清到底去没去。人不是这样过日子的：做过就是做过。
#
# 三步：
# 1. 注入时把真正摆到她眼前的素材卡记进 `evidence_shown`（每张卡 + 用户 + 时间）；
# 2. 她发出消息后，拿这条素材的题眼/双字关键词跟正文比对，命中 ≥2 个就记进
#    `materials_done`（life_material.note_done）；
# 3. 随后 3 轮里以「已经做了」的形式（`今天下午去楼下超市把缺的东西补上了`）再递
#    一次，并从「可能想做」那一批里剔掉。
#
# 判定放在出站钩子里，因为 Core 看不到模型生成的正文。整个链路 fail-open：记不进去
# 只是少了一次「已经做了」，绝不影响这一轮回复。
_EVIDENCE_SHOWN_KEY = "evidence_shown"
_EVIDENCE_SHOWN_TTL = 3600.0
_EVIDENCE_SHOWN_LIMIT = 24


def _remember_evidence(
    core: Any, user_id: str, cards: Any, now: float | None = None
) -> int:
    """把本轮真的摆到她眼前的素材卡记下来，等她说出口时对账。"""
    items = [card for card in list(cards or []) if isinstance(card, dict)]
    if not items:
        return 0
    scope = getattr(core, "scope", None)
    getter = getattr(scope, "get_self", None)
    updater = getattr(scope, "update_self", None)
    if not (callable(getter) and callable(updater)):
        return 0
    try:
        moment = float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        moment = time.time()
    try:
        rows = getter(_EVIDENCE_SHOWN_KEY, [])
        kept = []
        for row in list(rows or []):
            if not isinstance(row, dict):
                continue
            try:
                at = float(row.get("at") or 0.0)
            except (TypeError, ValueError):
                continue
            if moment - at < _EVIDENCE_SHOWN_TTL:
                kept.append(row)
        for card in items:
            kept.append({"user_id": str(user_id or ""), "at": moment, "card": dict(card)})
        if not _scope_write(scope, _EVIDENCE_SHOWN_KEY, kept[-_EVIDENCE_SHOWN_LIMIT:]):
            return 0
    except Exception:
        return 0
    return len(items)


def _match_evidence_said(
    core: Any, user_id: str, text: str, now: float | None = None
) -> int:
    """她这句话有没有真的提到某条素材；提到就记成「已经做了」。

    阈值与判定都在 `life_material.material_mentioned` 里（≥2 个实词命中），这里只
    负责取台账、写台账。返回记下的条数（诊断页用）。
    """
    body = str(text or "")
    if not body.strip():
        return 0
    scope = getattr(core, "scope", None)
    getter = getattr(scope, "get_self", None)
    updater = getattr(scope, "update_self", None)
    if not (callable(getter) and callable(updater)):
        return 0
    try:
        from .humanoid.services import life_material
    except Exception:
        return 0
    try:
        moment = float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        moment = time.time()
    try:
        rows = getter(_EVIDENCE_SHOWN_KEY, [])
        mine = [
            row for row in list(rows or [])
            if isinstance(row, dict)
            and str(row.get("user_id") or "") == str(user_id or "")
            and isinstance(row.get("card"), dict)
        ]
        cards = [row["card"] for row in mine]
        hits = life_material.material_mentioned(body, cards)
        if not hits:
            return 0
        try:
            minute = time.localtime(moment).tm_hour * 60 + time.localtime(moment).tm_min
            slot = life_material.slot_name(minute)
        except Exception:
            slot = ""
        done = getter(life_material.MATERIALS_DONE_KEY, [])
        for card in hits:
            done = life_material.note_done(done, card, moment, slot=slot)
        if not _scope_write(scope, life_material.MATERIALS_DONE_KEY, done):
            return 0
        # 命中的卡从「等对账」里删掉：同一件事不该在下一句里再被记一次。
        hit_keys = {str(card.get("anchor_key") or "") for card in hits}
        rest = [
            row for row in list(rows or [])
            if not (isinstance(row, dict) and str(row.get("card", {}).get("anchor_key") or "") in hit_keys)
        ]
        _scope_write(scope, _EVIDENCE_SHOWN_KEY, rest)
    except Exception:
        return 0
    return len(hits)


def _done_material_cards(
    core: Any, now: float | None = None
) -> tuple[list, set]:
    """把「已经做了」的素材翻成卡片，并把台账扣掉一轮。

    返回 `(cards, keys)`：`keys` 是仍然有效的题眼集合，调用方用它把同名素材从
    「可能想做」那一批里剔掉——同一件事不能既是「可能去做」又是「已经做了」。
    """
    scope = getattr(core, "scope", None)
    getter = getattr(scope, "get_self", None)
    updater = getattr(scope, "update_self", None)
    if not (callable(getter) and callable(updater)):
        return [], set()
    try:
        from .humanoid.services import life_material
    except Exception:
        return [], set()
    try:
        moment = float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        moment = time.time()
    try:
        rows = getter(life_material.MATERIALS_DONE_KEY, [])
        cards, updated, keys = life_material.done_cards(rows, moment)
        _scope_write(scope, life_material.MATERIALS_DONE_KEY, updated)
    except Exception:
        return [], set()
    return cards, keys


def _signals_row(core: Any, role_id: str) -> dict:
    """读信号文件里属于这个角色的那一份；读不到给 `{}`（不猜，也不抛）。"""
    signals = getattr(core, "signals", None)
    reader = getattr(signals, "read", None)
    if not callable(reader):
        return {}
    try:
        payload = reader()
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    by_bid = payload.get("by_bid")
    if role_id and isinstance(by_bid, dict) and by_bid:
        row = by_bid.get(str(role_id))
        return row if isinstance(row, dict) else {}
    return payload


def _provenance_line(
    core: Any, role_id: str, cards: Any, now: float | None = None
) -> dict:
    """她最近一次主动开口的出处：`{"line": str, "missing": bool}`。

    为什么只补出处、不重复原话：那句原话已经进了她的「说过的话」，这里再抄一遍，
    模型会以为她刚又说了一次。追问时缺的从来不是原话，是**这句话从哪来的**。
    `missing=True` 表示「她确实刚主动说过，但出处找不到」——调用方记一个诊断码，
    上下文里什么都不写（不编出处）。
    """
    row = _signals_row(core, role_id)
    if not row:
        return {"line": "", "missing": False}
    if not str(row.get("last_proactive_text") or "").strip():
        return {"line": "", "missing": False}
    try:
        moment = time.time() if now is None else float(now)
    except (TypeError, ValueError):
        moment = time.time()
    try:
        at = float(row.get("last_proactive_at") or 0.0)
    except (TypeError, ValueError):
        at = 0.0
    # 一天以前开的口不必带出处：追问发生在「刚聊过」的窗口里，把一天前的由头
    # 拽回当下只会跑题。
    if at <= 0 or moment - at > 86400.0:
        return {"line": "", "missing": False}
    # v3.1.6 口径（core-materials）：出处收在一个 provenance 字典里，键恰好
    # card_id / source / captured_at；扁平 last_proactive_* 只作为老数据的兜底。
    prov = row.get("provenance")
    if not isinstance(prov, dict):
        prov = row.get("last_proactive_provenance")
    if not isinstance(prov, dict):
        prov = {}
    card_id = str(prov.get("card_id") or row.get("last_proactive_card_id") or "").strip()
    source = str(prov.get("source") or row.get("last_proactive_source") or "").strip()
    captured = 0.0
    for raw in (prov.get("captured_at"), row.get("last_proactive_captured_at")):
        try:
            value = float(raw or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            captured = value
            break
    title = ""
    if card_id:
        for card in list(cards or []):
            if not isinstance(card, dict):
                continue
            if str(card.get("id") or "") != card_id:
                continue
            title = str(card.get("title") or "").strip()
            source = source or str(card.get("source") or "").strip()
            if captured <= 0:
                try:
                    captured = float(card.get("captured_at") or 0.0)
                except (TypeError, ValueError):
                    captured = 0.0
            break
    # 按 core-materials 的口径：card_id 与 source 都空就是「没出处」，不猜也不补。
    if not (source or title):
        return {"line": "", "missing": True}
    where = f"[{source}]" if source else ""
    what = title or "（只记到出处，没记到具体由头）"
    clock = _clock_text(captured) if captured > 0 else ""
    tail = f"（采集于{clock}）" if clock else ""
    return {
        "line": f"- 她上次主动开口的由头：{where}{what}{tail}；追问时就按这个说，别补细节。",
        "missing": False,
    }


def _inject_mark(req: Any) -> str:
    """这次请求的注入标记键。绑 id(req)：宿主换了请求对象就该重新注入。"""
    return f"_hc_injected_req_{id(req)}"



_TIME_GAP_EXTRA = "_hcore_conversation_gap_seconds"
_TIME_CAPTURED_EXTRA = "_hcore_conversation_time_captured"
_TIME_SESSIONS_KEY = "_conversation_time_sessions"
_TIME_SESSION_LIMIT = 256


def _update_conversation_time(
    core: Any, user_id: str, umo: str, now: float, persona_id: str = ""
) -> float | None:
    """Keep bounded role-local anchors, explicitly separated by user/session/persona."""
    session = str(umo or "").strip()
    if not session:
        return None
    identity = str(persona_id or "unresolved")
    material = f"{core.role_id}\0{user_id}\0{session}\0{identity}"
    key = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    records = core.scope.get_self(_TIME_SESSIONS_KEY, {})
    records = dict(records) if isinstance(records, dict) else {}
    try:
        current = float(now)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(current) or current <= 0:
        return None
    try:
        previous = float(records.get(key, 0.0))
    except (TypeError, ValueError):
        previous = 0.0
    if not math.isfinite(previous) or previous <= 0:
        previous = 0.0
    gap = current - previous if previous > 0 and current >= previous else None
    records.pop(key, None)
    records[key] = max(current, previous)
    while len(records) > _TIME_SESSION_LIMIT:
        records.pop(next(iter(records)))
    core.scope.set_self(_TIME_SESSIONS_KEY, records)
    return gap

def _event_extra(event: Any, key: str, default: Any = None) -> Any:
    """读 event 的 extra；宿主/替身没有这个 API 时给默认值，别把钩子炸掉。"""
    getter = getattr(event, "get_extra", None)
    if not callable(getter):
        return default
    try:
        return getter(key, default)
    except Exception:
        return default


def _set_event_extra(event: Any, key: str, value: Any) -> None:
    setter = getattr(event, "set_extra", None)
    if not callable(setter):
        return
    try:
        setter(key, value)
    except Exception:
        pass


def _existing_turn_id(event: Any) -> str:
    return str(_event_extra(event, "_hcore_turn_id", "") or "")


def _turn_id_for_event(event: Any) -> str:
    """同一事件/同一轮重放使用同一个 turn_id；新事件才生成新 id。"""
    existing = _existing_turn_id(event)
    if existing:
        return existing
    value = uuid.uuid4().hex
    _set_event_extra(event, "_hcore_turn_id", value)
    return value


def _request_holds_blocks(req: Any, blocks: Any) -> bool:
    """这几块文本是不是**真的还在**这个请求里（临时块 / contexts / system_prompt 任一处）。

    光看 id(req) 不够：宿主可能复用同一个请求对象、却在重试前清空
    `extra_user_content_parts`。那时标记还在、文本已经没了，只信标记会让这一轮
    一句背景都注入不进去。所以标记里存的是上次追加的原文，重放时逐块核对。
    """
    if not isinstance(blocks, (list, tuple)):
        return False
    wanted = [str(block) for block in blocks if str(block or "").strip()]
    if not wanted:
        return True
    haystack = ""
    parts = getattr(req, "extra_user_content_parts", None)
    if isinstance(parts, list):
        for part in parts:
            haystack += str(getattr(part, "text", "") or "")
    contexts = getattr(req, "contexts", None)
    if isinstance(contexts, list):
        for item in contexts:
            if isinstance(item, dict):
                haystack += str(item.get("content", "") or "")
    prompt = getattr(req, "system_prompt", None)
    if isinstance(prompt, str):
        haystack += prompt
    return all(block in haystack for block in wanted)


def _event_has_media(event: Any) -> bool:
    """这条消息带没带图片/语音/文件。

    为什么不能只看 message_str：AstrBot 把非文本消息转成占位符的写法随版本变。
    所以先看消息链里有没有非 Plain/Text 组件，再退回占位符正则——判错的代价是
    「带附件的一轮被当成纯收尾」，宁可多回一句。
    """
    try:
        chain = getattr(getattr(event, "message_obj", None), "message", None)
        if chain:
            for comp in chain:
                name = type(comp).__name__.lower()
                if name and "plain" not in name and "text" not in name:
                    return True
    except Exception:
        pass
    return _closing.has_media_text(getattr(event, "message_str", ""))


def _resolve_data_root(context: Any = None) -> Path:
    """AstrBot 数据目录（data/）：官方 API → context 的插件数据目录 → 相对 data/。

    老框架没有 astrbot.core.utils.astrbot_path 时不能 Path(None) 直接炸在 __init__——
    否则 4.0–4.5 会从「import 崩」变成「实例化崩」。回退口径与主动社交插件一致
    （那侧早已是三级回退），这里补齐。"""
    api = get_astrbot_data_path
    if callable(api):
        try:
            path = api()
            if path:
                return Path(path)
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} get_astrbot_data_path() 失败: {exc}")
    getter = getattr(context, "get_plugin_data_dir", None)
    if callable(getter):
        try:
            plugin_dir = getter()
            if plugin_dir:
                candidate = Path(plugin_dir).resolve()
                # get_plugin_data_dir 返回 data/plugin_data/<插件名>；目标是 data/。
                if candidate.parent.name == "plugin_data":
                    return candidate.parent.parent
                return candidate.parent
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} context.get_plugin_data_dir() 失败: {exc}")
    return Path("data").resolve()

# 「她这会儿在过什么」这一句，要不要进这一轮的上下文，取决于**对方是不是在问她此刻的事**。
#
# 这一个句子上已经翻过三次车，都记在这里：
#   · v2.29.0 之前每轮都写：日程事件一挂几个小时、每轮原样重发，于是她每条回复都带
#     「我在忙」——用户看到的是每句话都在报备；
#   · v2.29.0 改成一张「干嘛 / 干啥 / 在忙」的子串表 `_asked_about_activity`：换个说法
#     （「最近在忙什么项目」命中，「今天累不累」不命中）就问不出来，于是 v3.0.x 又把门
#     整个拆了，回到「日程槽位非空就进事实，说不说交给预算」（审核 注入生成 P-06 / #39）；
#   · 拆门之后第一个毛病原样回来了，而且更明显：模型拿到的是一句**已经成句的第一人称
#     事实**（「我这会儿窝在沙发上把攒的两集看完。」），最省力的做法就是把它说出来——
#     不问也说，句句都是日程。v2.27.1 的结论本来是「日程不进对话」（CHANGELOG「她是背景，
#     不是台词」），v3.0.x 又把它放了回去，同一个病第四次出现。
#
# 所以这里把门装回来，但只装在这一句上：关系阶段、心境、穿搭、外界照旧每轮都给，
# 只有「她此刻在做什么」要等对方问起。两边的代价都算过——漏判（该给没给）的后果是
# 她没拿到这件事、照人设自己说话，看不见，也正是 README 承诺的「插件不替她写台词」；
# 误判（不该给给了）的后果是这一轮可能多一句报备。宁可她不知道。
_ASKS_ABOUT_NOW = (
    "干嘛", "干啥", "干什么", "做什么", "做什么呢", "在做什么", "在干什么",
    "忙什么", "忙啥", "忙不忙", "在忙", "忙吗", "忙不忙呀", "有没有在忙",
    "这会儿在", "现在在", "今天在", "最近在", "在不在忙",
)


def _asks_about_now(said: str) -> bool:
    """对方这句话是不是在问她此刻在做什么。

    只决定「要不要把当前这一段日程递给她」，不决定别的。表宁宽不宁严：漏判的后果是
    她自己编一句，误判的后果是多一句报备，两个都比「每轮都在报备」轻。
    """
    text = (said or "").strip()
    if not text:
        return False
    return any(word in text for word in _ASKS_ABOUT_NOW)


# 「她这会儿正在X」里的 X 是**日程事件原文**，不是名词短语：日程兜底模板从 B1 起就
# 写「动词短语、不带主语」（「窝在沙发上把攒的两集看完」「坐在窗边发会儿呆」）。
# 旧模板一律加「正在」，于是拼出「她这会儿正在坐在窗边」「正在窝在沙发上」——
# 双重「在」的病句直接进了模型上下文。这里只加前缀、不改写动词：
# 事件本身已经是动作开头就原样用，否则才补一个「在」。
_ACT_HEADS = (
    "在", "正", "窝", "坐", "躺", "趴", "靠", "蹲", "啃", "刷", "看", "听", "写",
    "读", "玩", "做", "忙", "收拾", "等", "吃", "喝", "洗", "整理", "翻", "拐",
    "出门", "回", "煮", "跟", "把", "去", "接着", "认真", "挑", "睡",
)
# 例外：SLEEP_EVENT = "睡眠" 是代码里唯一写死的名词事件，加「在」不通
# （「她这会儿在睡眠」）。只给它一个说法，其余名词事件不猜。
_NOUN_EVENTS = {"睡眠": "睡着了"}


# 「她自己的情况」只在对方问到她本人时才给（v3.1.18）：跟「她此刻在做什么」同一个
# 道理——她一直知道自己的日子，但每轮都报备就成了表演。这里给的是事实（今天做过哪几
# 件事、睡了多久），不是「你要表现出累」这种指令；说不说由她自己定。
_ASKS_ABOUT_SELF = (
    "你今天", "今天怎么样", "过得怎么样", "过得如何", "都做了什么", "做了些什么",
    "累不累", "累吗", "困不困", "饿不饿", "睡得好", "睡好没", "睡够", "身体",
    "心情", "感觉怎么样", "还好吗", "难受吗", "不舒服吗", "是不是累了",
)


def _asks_about_self(said: str) -> bool:
    """对方这句话是不是在问她本人（不是问她这会儿在忙什么）。"""
    text = (said or "").strip()
    if not text:
        return False
    return any(word in text for word in _ASKS_ABOUT_SELF)


def _self_state_line(core: Any) -> str:
    """她今天到现在是什么样的一天：做过哪几件事、睡了多久。

    只给事实，不给「所以你现在应该显得很累」这种指令——知不知道是一回事，说不说
    是她自己的事。拿不到就返回空串，这一段就不出现。
    """
    parts: list[str] = []
    try:
        segs = core.schedule.display_segments() or []
    except Exception:
        segs = []
    done: list[str] = []
    for seg in segs[-8:]:
        if not isinstance(seg, dict):
            continue
        if seg.get("status") or seg.get("sleep"):
            continue
        event = str(seg.get("event") or "").strip()
        if event and event not in done:
            done.append(event)
    if done:
        parts.append("今天到现在做过的事：" + "、".join(done[-5:]))
    try:
        snap = core.soma.snapshot() or {}
        last = float(snap.get("last_sleep_hours") or 0.0)
        debt = float(snap.get("sleep_debt") or 0.0)
        if last > 0:
            line = f"昨夜睡了 {last:g} 小时"
            if debt >= 0.5:
                line += f"，这两天还欠着 {debt:g} 小时"
            parts.append(line)
    except Exception:
        pass
    if not parts:
        return ""
    return "她自己的情况：" + "；".join(parts)


def _relation_stage_guidance(stage_id: Any) -> str:
    guidance = {
        0: "若眼下有自然共同话题，可以从当下话题慢慢熟悉；不必追问或分享私事。",
        1: "共同兴趣自然出现时，可以多分享一点真实偏好；不必刻意找话题。",
        2: "可在合适时接续共同话题或更直接表达想法；是否主动由此刻心意决定。",
        3: "可以坦率分享在意或真实想法；不要求固定问候，也不替对方做决定。",
    }
    try:
        return guidance.get(int(stage_id), "")
    except (TypeError, ValueError):
        return ""


def _state_note(core: Any, user_id: str, char_name: str = "", user_name: str = "",
                is_group: bool = False, said: str = "") -> str:
    """I1/I2：算「此刻的她」那一段（关系阶段 + 心境 + 手头未完的事 + 外界 + 穿搭）。

    它每轮都在变，调用方把它当临时内容块发出去（不落会话历史），不写进 system_prompt——
    否则整段提示词的前缀缓存会逐轮失效。日程与外界走这里、不进事实块（I2）：
    单独成段只当她「知道」，要不要提由她自己定。

    其中「她此刻在做什么」这一句还要再过一道门（`_asks_about_now`）：对方没问就不给，
    见 _ASKS_ABOUT_NOW 上面那段。其余几项（关系、心境、待办、穿搭、外界）每轮都给。
    """
    try:
        from .humanoid import injection as _injection
        from .humanoid import state_snapshot
        from .humanoid.prompt_builder import build_state_note
        # 关系阶段/心境只在 mood 可读时才算：mood_enabled_in_group=False 时，群聊里的
        # 陌生人直接 mood.profile() 会现建一份档案（并 mark_dirty），绕过「群里不给
        # 陌生人建档」的闸门。readable() 是插件里唯一的判据入口，三处都调它。
        cfg = core.prompt_builder.config
        try:
            readable = core.mood.readable(
                user_id, is_group,
                enabled=cfg.mood_enabled, in_group=cfg.mood_enabled_in_group,
            )
        except Exception:
            readable = False
        stage_id = None
        stage = tone = style = ""
        if readable:
            # 关系阶段走 state_snapshot 的唯一一份（好感 + 相处时长），门面 / 情绪 /
            # 里程碑读的也是它——原来每处各算一遍，同一轮能算出两个档位
            # （审核 状态与人设 1 / 注入生成 P-01）。
            try:
                _relation = state_snapshot.relation_of(
                    core.mood.profile(user_id) or {},
                    core.now_epoch(),
                    tz=state_snapshot.tz_of(core),
                )
                if _relation.available:
                    stage = _relation.stage_phrase
                    stage_id = int(_relation.stage_id)
            except Exception:
                stage = ""
                stage_id = None
            if not is_group and stage:
                growth = _relation_stage_guidance(stage_id)
                if growth:
                    stage = f"{stage.rstrip('。')}；关系互动参考（可选）：{growth.rstrip('。')}"
            tone = core.mood.current_tone(user_id)
            style = core.mood.style_tendency(user_id)
        # 「她此刻在做什么」只在对方问起时才给（理由见 _ASKS_ABOUT_NOW 上面那段）。
        # 门开的时候也不改事件原文，只补一个前缀——事件本身是动词短语，再加「在」
        # 会拼出「她这会儿正在坐在窗边」。
        day = ""
        if _asks_about_now(said):
            try:
                slot = core.schedule.current_slot() or {}
                event = str(slot.get("event", "") or "").strip()
                loc = str(slot.get("location", "") or "").strip()
                if event:
                    if slot.get("status"):
                        # 兜底段的 `status` 标记（见 schedule.dynamic_segment）：event
                        # 是处境词，不是真发生的动作。补「在」会拼出「她这会儿在有点
                        # 饿了」；原样接又会把「把桌子擦了」说成完成态。只有不像动作
                        # 的处境词才当状态说出来，动作式的一律不提。
                        if not event.startswith(_ACT_HEADS):
                            day = f"她这会儿{event}" + (f"（{loc}）" if loc else "")
                    else:
                        head = _NOUN_EVENTS.get(event) or (
                            event if event.startswith(_ACT_HEADS) else "在" + event
                        )
                        day = f"她这会儿{head}" + (f"（{loc}）" if loc else "")
            except Exception:
                day = ""
        # 她自己的情况（v3.1.18）：只在对方问到她本人时给；问「在做什么」时不重复给
        # ——那一条已经由上面 day 覆盖。日程是她自己的，她一直知道；报备才需要理由。
        self_line = ""
        if _asks_about_self(said) and not _asks_about_now(said):
            try:
                self_line = _self_state_line(core)
            except Exception:
                self_line = ""
        # 她手上还没做完的那几件事（`ongoing_tasks`，跨天跟着她）也进这一段。
        # 它本来就只被送去社交侧，从没进过普通对话的注入——于是她「手头正压着件事」
        # 这件事，在跟人聊天时根本不在场。放这里是**免费的**：这一段本来就是每轮重发的
        # 临时块，多几行不增加任何前缀缓存代价（真正要省的是 system_prompt）。
        # 它属于 I2「日程与外界」：单独成段只当她「知道」，要不要提由她自己定；
        # 不进事实块，免得被当成一条要回应的内容。
        #
        # 它跟「她此刻在做什么」不是一回事，所以不跟着上面那道门一起关：日程是这一小时
        # 在做什么（说出口就成报备），这个跨天跟着她、也不带「正在」，是她的待办，
        # 对方不问也可以知道。
        try:
            ongoing = [str(t).strip() for t in (core.schedule.ongoing_tasks() or []) if str(t).strip()]
        except Exception:
            ongoing = []
        ongoing_line = ""
        if ongoing:
            # 一件也说「还没做完的事」，不说「几件」——件数在 1~3 之间，写死量词会数错。
            ongoing_line = "她手上还没做完的事：" + "、".join(ongoing)
        # 身体事实**不在这里**：每轮 `core.build_injection()` 返回的「〔她的身体与生活〕」
        # 事实块已经带着 `soma.feelings()` 的档位词（medium 档 2 条、full 档 5 条，
        # 同一套阈值）。v2.28.1 曾在这里再拼一遍，结果是同一句话在一轮请求里出现两次
        # ——现在由 `tests/test_v2281_body_in_chat.py` 盯着「只出现一次、且来自 injection」。
        #
        # 外界（几点/几号/周几/季节/城市/天气）与穿搭都进这一段当背景，不进事实块：
        # 单独成段、只当她「知道」，要不要提由她自己定。
        world = ""
        try:
            # 按会话分桶（审核 P-08 #41）：天气那句的去重状态以前是整个角色一份，
            # 一个会话把「阴，气温 8℃」讲过之后，另一个会话 4 小时内再也拿不到它。
            # user_id 在私聊/群聊都非空，正好当桶键。
            world = core.prompt_builder.background_note(key=user_id)
        except Exception:
            world = ""
        # 穿搭：与天气/季节同一类背景——她只「知道」自己穿着什么，要不要提由她自己定。
        try:
            outfit_note = core.outfit_line()
        except Exception:
            outfit_note = ""
        if outfit_note:
            world = "；".join(p for p in (world, outfit_note) if p)
        # 取舍与预算（R7 / 审核 注入生成 P-05 #38）：这一段以前**没有任何上限**，而事实块
        # 走严格预算——「背景」比「事实」还长，且同一件事可以在两处各说一遍。现在两处都走
        # injection 的 select/render：字数红线取最窄的 mood_only 档（这一段本来就是几个短句），
        # token 预算给配置总额的一半，另一半留给事实块。
        facts = [
            _injection.Fact(key, text, priority=prio)
            for key, text, prio in (
                ("state_stage", stage, 9.0),
                ("state_tone", tone, 8.0),
                ("state_day", day, 7.0),
                ("state_self", self_line, 6.8),
                ("state_ongoing", ongoing_line, 6.5),
                ("state_style", style, 6.0),
                ("state_world", world, 3.0),
            )
            if text
        ]
        if not facts:
            return ""
        try:
            budget = int(getattr(cfg, "inject_token_budget", 3500) or 3500)
        except Exception:
            budget = 3500
        body = _injection.render(
            _injection.select(
                facts,
                budget_tokens=max(64, budget // 2),
                max_chars=_injection.INJECT_MAX_CHARS["mood_only"],
            )
        )
        if not body:
            return ""
        return build_state_note(char_name, user_name, body)
    except Exception:
        return ""


def _response_text(response: Any) -> str:
    """从 LLM 响应里取她真正输出的话。取不到就空串——**不拿对象 repr 冒充**。

    AstrBot 的 LLMResponse 用 completion_text；旧版/兼容对象可能只有 result_chain。
    """
    if response is None:
        return ""
    for attr in ("completion_text", "text"):
        value = getattr(response, attr, None)
        # 分段流式时 `completion_text` 会被占位文本顶住（「(Model response will be
        # rendered here)」）。那不是她说的话，以前它一路进了 `spoke_log`、情绪分析
        # 和提示词（v3.1.35 修）。遇到占位符就当这一项没取到，继续往下找。
        if isinstance(value, str) and value.strip() and not is_placeholder(value):
            return value
    chain = getattr(response, "result_chain", None)
    getter = getattr(chain, "get_plain_text", None)
    if callable(getter):
        try:
            plain = getter()
            if (
                isinstance(plain, str)
                and plain.strip()
                and not is_placeholder(plain)
            ):
                return plain
        except Exception:
            pass
    return ""


# 常用项里各类型的写法：布尔能接受 开/关/是/否/true/false，枚举认面板那几个值。
_BOOL_WORDS = {
    "开": True, "关": False, "是": True, "否": False, "on": True, "off": False,
    "true": True, "false": False, "1": True, "0": False, "要": True, "不要": False,
}
_ENUM_WORDS = {
    "inject_activity_context": {"medium", "full", "mood_only"},
    "environment_mode": {"private", "group", "both"},
}
# 命令行只能传字符串，这些项必须显式转成 int，否则写回配置文件的是 "60" 而不是 60。
# 合法区间与 `HumanoidConfig.from_raw` 共用 config.py 里的那一份：以前这里只做
# `int(text)`、没有范围检查，`/拟人 设置 预算 -1` 会把 -1 原样写进配置，解析时被
# 钳到 0（= 不限额度），而回执说「已设为 -1」——意图完全反转且事后无从察觉。
_INT_KEYS = frozenset(INT_SETTING_RANGES)


def _interval_conflict(new_min: int, current_max: Any) -> int | None:
    """`/拟人 设置 间隔` 的交叉校验：下限越过上限时返回那个上限，否则 None。

    `间隔` 只写 `schedule_min_interval_minutes`，没有这一道就能造出 `120~60` 的
    倒置区间：抽随机时 `hi <= lo` 会静默退化成固定值，而 `_settings_summary` 与
    诊断还各按自己的口径打印（一个说「120~60 随机」、一个说「120 分钟」）。
    """
    try:
        limit = int(current_max)
    except (TypeError, ValueError):
        return None
    return limit if new_min > limit else None


def _coerce_setting(key: str, value: str, current: Any) -> Any:
    """把命令行上的一句话翻成这一项该存的类型。认不出来时返回 None，让调用方报错。"""
    text = (value or "").strip()
    if isinstance(current, bool) or key in ("schedule_use_persona", "use_llm_schedule", "debug_mode"):
        lowered = text.lower()
        for word, flag in _BOOL_WORDS.items():
            if lowered == word.lower():
                return flag
        return None
    if key in _INT_KEYS:
        # 不走下面的默认分支：那一路会把 "60" 当字符串写进配置文件。
        try:
            number = int(text)
        except ValueError:
            return None
        low, high = INT_SETTING_RANGES[key]
        # 越界不钳制、直接拒绝：写进去的是用户的原话，钳制只会让回执与生效值对不上。
        return number if low <= number <= high else None
    if key in _ENUM_WORDS:
        lowered = text.lower()
        return lowered if lowered in _ENUM_WORDS[key] else None
    if key == "admin_qq":
        items = [part.strip() for part in re.split(r"[,，\s]+", text) if part.strip()]
        return items or None
    if not text:
        return None
    return text


def _field_type_name(key: str) -> str:
    """配置项的声明类型名（bool / int / float / str / tuple / list / dict）。

    from __future__ 让注解在运行时是字符串，这里只做子串判定：命中顺序必须是
    bool -> int -> float -> tuple/list/dict -> str，否则 "tuple[str, ...]" 会被
    当成 str。set 归一成 list：JSON 里没有 set，面板只该看到数组。
    """
    field = HumanoidConfig.__dataclass_fields__.get(key)
    low = str(getattr(field, "type", "") or "").lower()
    for name in ("bool", "int", "float", "tuple", "list", "dict", "set"):
        if name in low:
            return "list" if name == "set" else name
    return "str"


def _typed_setting_value(key: str, value: Any) -> tuple[bool, Any]:
    """把面板/指令给的值转成配置项声明的类型。返回 (ok, value)。

    面板走 JSON，值已经是 bool/number/list；指令走字符串，要先解析。两条路都得过
    这一道闸：只有指令那条路有 _coerce_setting 时，面板若直接把字符串写进 int 项，
    解析层会静默退回默认值，用户看到的是「设了没反应」。
    """
    kind = _field_type_name(key)
    if kind == "bool":
        if isinstance(value, bool):
            return True, value
        text = str(value).strip().lower()
        if text in ("1", "true", "on", "yes", "开", "是"):
            return True, True
        if text in ("0", "false", "off", "no", "关", "否"):
            return True, False
        return False, value
    if kind == "int":
        try:
            out = int(value) if isinstance(value, int) and not isinstance(value, bool) else int(float(str(value).strip()))
        except (TypeError, ValueError):
            return False, value
        limits = INT_SETTING_RANGES.get(key)
        if limits is not None and not (int(limits[0]) <= out <= int(limits[1])):
            return False, value
        return True, out
    if kind == "float":
        try:
            out = float(value)
        except (TypeError, ValueError):
            return False, value
        if out != out or out in (float("inf"), float("-inf")):
            return False, value
        return True, out
    if kind in ("tuple", "list"):
        if isinstance(value, (list, tuple)):
            return True, list(value)
        text = str(value).strip()
        if not text:
            return True, []
        parts = re.split(r"[,，、\s]+", text)
        return True, [part.strip() for part in parts if part.strip()]
    if kind == "dict":
        return (True, value) if isinstance(value, dict) else (False, value)
    return True, str(value)


class HumanoidCore(Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        data_root = _resolve_data_root(context)
        data_dir = data_root.joinpath(*DATA_SUBDIR)
        self._migrate_defaults(config, data_dir)
        self._config_box = ConfigBox(config)
        self._config_version = 1
        # 面板审计与导出要拿数据目录；以前它是 initialize 里的局部变量。
        self._data_dir = data_dir
        # 网页面板后端：宿主提供 register_web_api 才会真正挂上路由（4.27.5~4.29 没有）。
        self._panel_api: PanelApi | None = None

        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()
        # 输入状态（正在输入）：按会话跑一个高频上报的小任务，纯装饰，出错不影响回复。
        # P2-12：最小上报间隔下限 + 单条回复最大帧数（新配置项由 A 补；未补时用默认值兜底）。
        self._input_state = InputStateNotifier(
            logger,
            interval=getattr(self._config, "input_state_interval_seconds", 0.5),
            timeout=getattr(self._config, "input_state_timeout_seconds", 120.0),
            min_interval=getattr(self._config, "input_state_min_interval_seconds", 0.3),
            max_frames=getattr(self._config, "input_state_max_frames", 60),
        )
        # 记忆联动的桥接对象：短 TTL 缓存 + 失败后限时重试（P2-24）。插件加载顺序不保证，
        # 构造时对面可能还没就绪；对面后加载/热重载之后必须能自愈，不能「解析失败一次就永久失效」。
        self._memory_bridge_obj: Any = None
        self._memory_bridge_checked_at = 0.0
        self._memory_bridge_resolved = False
        # 注入通道（temp_parts/contexts/system_prompt/空）：给 /拟人 诊断 与测试看。
        self._inject_channel = ""
        self._inject_fallback_warned = False
        # 收尾守卫（v3.1.4）：会话 → 最近几条来去的轻量记录。宿主的会话历史只有
        # role/content、没有时刻，而「她上一句是多久以前说的」正是收尾判定必须知道的
        # 事（窗口外就该正常回）。只进内存，重启即清空——清空只会让判定退回放行。
        self._closing_windows: dict[str, _closing.DialogueWindow] = {}
        # 只提示一次的失败（注入两段各自降级用）：每轮重放都刷同一条 warning 没有意义。
        self._warned_once: set[str] = set()
        # 写回侧：每个角色最近一次**已经写过**的过程名，以及最近 24 小时写了几条。
        # 进程内内存即可——重启后第一次只记账不写（见 `_write_finished_process`）。
        self._last_written_process: dict[str, str] = {}
        self._life_write_stamps: dict[str, list[float]] = {}
        # 最近一次**写失败**的时刻（按角色）。见 LIFE_WRITE_RETRY_BACKOFF。
        self._life_write_failed_at: dict[str, float] = {}
        # 这一次「过程结束」被看见的时刻（按角色）：它进幂等键，所以同一件事在额度/
        # 退避/失败重试之间必须保持不变，写成功后才清（见 _write_finished_process）。
        self._life_event_seen_at: dict[str, float] = {}
        # 兄弟 bot 互聊护栏：同平台另一个 bot 可以聊，但同一对角色在窗口内最多连续
        # 放行 N 次；真人一开口清零（见 `humanoid/sibling_chat.py`）。窗口与次数以前
        # 是硬编码 600 秒 / 3 次，部署里改不了，现在走配置。
        self._sibling_guard = SiblingChatGuard(
            window_seconds=getattr(self._config, "sibling_window_seconds", 600.0),
            max_turns=getattr(self._config, "sibling_max_turns", 3),
        )
        # 会话 → 这个会话里最近一次出现的兄弟 bot id。额度是按 (role, peer) 记的，
        # 真人开口只该清「刚刚还在说话的那条链」；没有这份记录就只能清该角色名下
        # 全部 peer，A 群有人说话会把 B 群那对 bot 的额度一起放开。
        self._sibling_peer_by_umo: dict[str, str] = {}

        state_path = data_dir / "state.json"
        # 精力上限的唯一来源是配置 max_energy：存档层只负责把坏值钳回合法区间。
        self._state_store = StateStore(
            state_path,
            lambda: self._config.state_flush_interval_seconds,
            logger,
            energy_cap_provider=lambda: getattr(self._config, "max_energy", 100.0),
        )

        clock = Clock(lambda: self._config)
        today = clock.today_str()
        self._state_store.load(today, self._config.cycle_length)
        # P2-08：进程内维护「见过的角色 id」（兄弟 bot 识别 + 门面/门禁判断用），
        # 从已加载的状态初始化一次；之后只在新角色实例创建时增长。
        self._known_roles: set[str] = set()
        self._refresh_known_roles()
        # 旧 BOT 桶残留自检（只读、不删数据）：绑定人格后 roles[<bot id>] 里的用户
        # 与 self.basics 再也没有读取路径（role_scope.py:218-247），残留会一直躺在
        # state.json 里，让文件看起来像「角色叫 A、别名却指向 B」。命中就报一次。
        log_legacy_role_buckets(self._state_store.data, logger.warning, LOG_PREFIX)

        self.resolver = ProviderResolver(context, logger)
        # 闸门建在网关这一层：网关全局只有一份，所有 bot 共用它，
        # 所以每日预算与最小间隔是整个插件一起算的，不是每个 bot 各有一份。
        self.call_gate = CallGate(lambda: self._config, logger)
        # 每日额度落盘。以前只在内存里，重启一次就归零——「一天 N 次」实际上
        # 是「每次重启再来 N 次」，而诊断页里看不出来。
        self.call_gate.bind_ledger(data_dir / "llm_usage.json")
        # 「每个角色最后一次有人说话」也落盘（v3.1.35）。不落盘的话重启后所有角色都
        # 变成「从没人跟她说过话」，日程生成会被空闲静默整段挡掉。
        self.call_gate.bind_interactions(data_dir / "llm_interactions.json")
        self.gateway = LLMGateway(
            self.resolver, lambda: self._config, logger, gate=self.call_gate
        )
        # 日程得按她真正在用的那个人格来排，而不是按插件里一个十二选一的标签。
        self.persona_source = PersonaSource(context, logger)

        self.role_manager = RoleManager(
            state_store=self._state_store,
            config_provider=lambda: self._config,
            logger=logger,
            resolver=self.resolver,
            gateway=self.gateway,
            fetch_json=self._fetch_json,
            data_root=data_root,
            persona_source=self.persona_source,
        )

        self.engine = HumanoidEngine(
            context, self._config_box, data_dir, logger, self._fetch_json, self.role_manager
        )

        # 把活着的实例登记到模块级，供 `get_core_facade()` 取用。插件被卸载/重载时
        # `terminate()` 会清掉它，否则别的插件会拿到一个已经停掉的角色管理器。
        # 代次自增：重载时新旧实例可能短暂共存，旧实例的 terminate 不许清掉新实例
        # 的登记（P2-03），门面按代次校验（P1-B）。
        global _ACTIVE_PLUGIN, _FACADE, _PLUGIN_GENERATION
        _PLUGIN_GENERATION += 1
        self._generation = _PLUGIN_GENERATION
        _ACTIVE_PLUGIN = self
        _FACADE = None

        logger.info(f"{LOG_PREFIX} 插件已加载 (v{__version__})")

    @property
    def _config(self) -> HumanoidConfig:
        return self._config_box.value

    @staticmethod
    def _migrate_defaults(raw_config: Any, data_dir: Path) -> None:
        """把仍等于旧默认值的配置项一次性提升

        标记只在**真正落盘成功之后**才写。以前不是：`save_config` 不可调用时
        （普通 dict，或框架换了配置对象）改动只留在内存里，日志却宣告「已提升」、
        标记也照样写下——下次启动 AstrBot 从磁盘读回旧值，而标记让迁移**永远**
        不再跑。用户看到的是一句「已提升」，实际一条都没生效。
        """
        if not isinstance(raw_config, dict):
            return
        marker = data_dir / DEFAULTS_MIGRATION_MARK
        applied = _read_applied_migrations(marker)
        changes = {
            key: value
            for key, value in plan_default_migrations(raw_config).items()
            if key not in applied
        }
        if not changes:
            return
        for key, value in changes.items():
            raw_config[key] = value
        save = getattr(raw_config, "save_config", None)
        if not callable(save):
            # 改动只在内存里，重启就没了。**绝不能写标记**：写了之后下次启动读到的是
            # 旧值，而标记让这几条迁移永远不再重试。
            logger.warning(
                f"{LOG_PREFIX} 配置对象不可写（没有 save_config），默认值迁移未落盘、本次跳过："
                + "、".join(changes)
            )
            return
        try:
            save()
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 默认值迁移写回失败，下次启动重试: {exc}")
            return
        logger.info(
            f"{LOG_PREFIX} 已提升旧默认值："
            + "、".join(f"{key}={value!r}" for key, value in changes.items())
        )
        _write_applied_migrations(marker, applied | set(changes))

    def _start_panel(self) -> None:
        """注册网页面板后端。

        为什么单独一个方法并自己兜住异常：面板只影响网页入口，坏了不该让插件加载
        失败；4.27.5~4.29 的宿主没有 register_web_api，register 会返回空列表并留
        一行 info，这里不刷 warning。
        """
        self._panel_api = None
        try:
            self._panel_api = PanelApi(self, logger, getattr(self, "_data_dir", None))
            routes = self._panel_api.register(getattr(self, "context", None))
            logger.info(f"{LOG_PREFIX} 面板接口已注册 {len(routes)} 个: '{", ".join(routes)}'")
        except Exception as exc:  # noqa: BLE001 - 面板坏了不该让插件加载失败
            logger.warning(f"{LOG_PREFIX} 面板接口注册失败: {exc}")
            self._panel_api = None

    def _stop_panel(self) -> None:
        """摘掉自己这一份面板路由。

        停用（不是重载）时宿主不会清 registered_web_apis，旧 handler 会一直留在表里
        指向已经停掉的实例。重载时新实例已经注册过同 route，unregister 靠 handler
        归属判断，不会误删新的那一份。
        """
        api = getattr(self, "_panel_api", None)
        if api is None:
            return
        try:
            dropped = api.unregister(getattr(self, "context", None))
            if dropped:
                logger.info(f"{LOG_PREFIX} 面板接口已注销 {dropped} 个")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"{LOG_PREFIX} 注销面板接口失败: {exc}")
        finally:
            self._panel_api = None

    def apply_setting(self, key: str, value: Any, label: str = "") -> dict:
        """写一项配置并立刻生效。**指令与面板共用这一条通道。**

        为什么要有这个方法：面板多出一个设置页，如果它自己写 raw_config + save_config，
        就会绕过指令路径里的类型校验与「间隔下限不能大于上限」校验——同一个键两条
        写入路径行为不同，是最难查的那种不一致。

        返回 {"ok", "key", "effective", "saved", "message"}：ok=False 时 message 就是给
        用户看的原因；ok=True 时 effective 是**解析层生效值**（不一定是用户输入：字符
        串会被转成声明的类型），面板直接回显它，用户看到的就一定是真在跑的数值。
        """
        name = label or str(key)
        raw_config = self._config_box.raw
        if not isinstance(raw_config, dict):
            return {
                "ok": False,
                "key": key,
                "effective": None,
                "saved": False,
                "message": "配置不是可写的字典，这次没改。请重启插件后再试。",
            }
        known = key in raw_config or key in HumanoidConfig.__dataclass_fields__
        if not known:
            return {
                "ok": False,
                "key": key,
                "effective": None,
                "saved": False,
                "message": f"不认识这一项 {key}",
            }
        current = raw_config.get(key)
        ok, new_value = _typed_setting_value(key, value)
        if not ok:
            limits = INT_SETTING_RANGES.get(key)
            extra = f"（合法范围 {limits[0]}~{limits[1]}）" if limits is not None else ""
            return {
                "ok": False,
                "key": key,
                "effective": current,
                "saved": False,
                "message": f"「{value}」不是这一项能接受的值{extra}。当前值：{current!r}",
            }
        # 间隔是一对：只写下限会让 120 下限 / 60 上限 这种倒置区间成立。面板上是两根
        # 滑杆，撞车概率远高于指令，所以**两个方向都挡**（旧指令路径只挡了下限）。
        if key in ("schedule_min_interval_minutes", "schedule_max_interval_minutes"):
            other_key = (
                "schedule_max_interval_minutes"
                if key == "schedule_min_interval_minutes"
                else "schedule_min_interval_minutes"
            )
            try:
                here, other = int(new_value), int(raw_config.get(other_key))
                inverted = here > other if key == "schedule_min_interval_minutes" else other > here
            except (TypeError, ValueError):
                inverted = False
            if inverted:
                if key == "schedule_min_interval_minutes":
                    detail = f"间隔下限 {here} 不能大于上限 {other}"
                else:
                    detail = f"间隔上限 {here} 不能小于下限 {other}"
                return {
                    "ok": False,
                    "key": key,
                    "effective": current,
                    "saved": False,
                    "message": f"{detail}，这次没改。先把对侧改到能容纳它的位置。",
                }
        raw_config[key] = new_value
        saved = True
        save = getattr(raw_config, "save_config", None)
        if callable(save):
            try:
                save()
            except Exception as exc:  # noqa: BLE001 - 写盘失败要如实回执，不能装作成功
                saved = False
                logger.warning(f"{LOG_PREFIX} 设置写回失败: {exc}")
        # 所有服务都拿 `lambda: box()` 读配置，换掉内部实例就全链路生效。
        self._config_box.reload()
        effective = getattr(self._config, key, new_value)
        message = f"✅ {name} 已设为 {effective!r}"
        if not saved:
            message += "（未能写入配置文件，重启后会回到旧值）"
        return {
            "ok": True,
            "key": key,
            "effective": effective,
            "saved": saved,
            "message": message,
        }

    def diagnostics_bundle(self, role_id: str = "") -> dict:
        """诊断页要的那一份东西：与 /拟人 诊断 同一份报告，外加状态体积与配置错误横幅。

        为什么不让面板自己拼：诊断报告是十几节的固定格式，拼第二遍就会与命令输出
        「同一件事两种说法」。这里只做**取数**，正文由 engine.diagnostics_text 给。
        任何一项取不到都只影响自己那一段，不让整页打不开。
        """
        rid = str(role_id or "").strip()
        result: dict = {"role_id": rid}
        core = None
        try:
            if rid:
                core = self.role_manager.get_existing(rid)
            if core is None:
                existing = self.role_manager.get_all()
                core = existing[0] if existing else None
        except Exception as exc:  # noqa: BLE001 - 取不到实例只影响正文
            result["core_error"] = f"{type(exc).__name__}: {exc}"
        if core is not None:
            result["role_id"] = str(getattr(core, "role_id", rid) or rid)
            try:
                result["text"] = self.engine.diagnostics_text(core)
            except Exception as exc:  # noqa: BLE001 - 与 /拟人 诊断 同样的兜底
                result["text"] = f"诊断生成失败：{type(exc).__name__}: {exc}"
            try:
                result["state_size"] = list(state_size_lines(core) or [])
            except Exception as exc:  # noqa: BLE001
                result["state_size"] = [f"状态体积取不到：{type(exc).__name__}: {exc}"]
            try:
                scope = getattr(core, "_scope", None)
                users = getattr(scope, "data", None)
                if isinstance(users, dict):
                    raw_users = users.get("users")
                    if isinstance(raw_users, dict):
                        result["user_count"] = len(raw_users)
            except Exception:
                pass
        else:
            result["text"] = "还没有活着的角色实例：先让 bot 收到一条消息再来。"
        try:
            result["banner"] = list(config_error_banner(self._config_box.load_error) or [])
        except Exception as exc:  # noqa: BLE001
            result["banner"] = [f"配置错误横幅取不到：{type(exc).__name__}: {exc}"]
        return result
    async def initialize(self) -> None:
        """插件初始化：起落盘循环与各个角色的后台循环（v3.0.0 加失败回滚，P2-02）。

        以前没有回滚：`_state_store.start()` 起了 flush 任务、`_ACTIVE_PLUGIN` 也已在
        `__init__` 登记；任一步失败后插件处于「半死」状态（后台任务泄漏、门面可用但
        角色没起来），框架重试时还可能叠出第二个 flush 循环。现在失败就按启动逆序回滚
        并把异常上抛，让框架看到一个明确的加载失败。
        """
        global _ACTIVE_PLUGIN, _FACADE
        try:
            await self._state_store.start()
            await self.role_manager.start()
            for core in self.role_manager.get_all():
                core.schedule.current_slots()
            self._refresh_known_roles()
            # 面板注册放在主链路之后，且自己不抛异常：面板坏了不该让插件加载失败。
            self._start_panel()
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 初始化失败，回滚已启动的资源: {exc}", exc_info=True)
            try:
                await self.role_manager.stop()
            except Exception as stop_exc:
                logger.warning(f"{LOG_PREFIX} 回滚角色管理器失败: {stop_exc}")
            try:
                await self._state_store.stop()
            except Exception as stop_exc:
                logger.warning(f"{LOG_PREFIX} 回滚状态落盘失败: {stop_exc}")
            # 门面也必须失效：否则别的插件会拿到一个「上下文已按失败路径停掉」的门面。
            if _ACTIVE_PLUGIN is self:
                _ACTIVE_PLUGIN = None
                _FACADE = None
            raise

    async def terminate(self) -> None:
        global _ACTIVE_PLUGIN, _FACADE
        # 先摘掉门面再停：停的过程中别的插件来问，应该拿到 None 而不是半个死对象。
        # 只摘**自己**那一份登记（P2-03）：重载时新实例可能已经登记，旧实例的
        # terminate 绝不能把新实例清掉。
        if _ACTIVE_PLUGIN is self:
            _ACTIVE_PLUGIN = None
            _FACADE = None
        self._stop_panel()
        # P2-01：清理段用 try/finally 保证「状态一定落盘、session 一定关」。
        # 以前任何一步抛错就跳过后续，卸载变成报错事件、这轮状态还可能丢。
        try:
            await self._input_state.stop_all()
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 停止输入状态上报失败: {exc}")
        try:
            await self.role_manager.stop()
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 停止角色管理器失败: {exc}")
        finally:
            try:
                await self._state_store.stop()
            except Exception as exc:
                logger.warning(f"{LOG_PREFIX} 卸载时状态落盘失败（不影响使用）: {exc}")
            finally:
                session, self._session = self._session, None
                if session is not None and not session.closed:
                    try:
                        await session.close()
                    except Exception as exc:
                        logger.debug(f"{LOG_PREFIX} 关闭 aiohttp session 失败: {exc}")

    async def cleanup(self) -> None:
        await self.terminate()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            async with self._session_lock:
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession()
        return self._session

    def _weather_proxy(self) -> str | None:
        """天气出网代理：留空返回 None = 直连（issue #11 新增 weather_proxy）。

        AstrBot 的 aiohttp 不读系统代理，国内直连 api.openweathermap.org 常年
        `getaddrinfo failed` / `TimeoutError`（2026-11-13 与 11-15 的日志各有实例），
        缓存于是停在最后一次成功那天，注入里只剩一句「天气数据过期了」。
        """
        try:
            proxy = str(getattr(self._config, "weather_proxy", "") or "").strip()
        except Exception:
            return None
        return proxy or None

    async def _fetch_json(self, url: str, timeout: float) -> dict[str, Any]:
        session = await self._ensure_session()
        try:
            async with session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=timeout),
                proxy=self._weather_proxy(),
            ) as response:
                response.raise_for_status()
                return await response.json()
        except Exception as exc:
            # aiohttp 的 ClientResponseError.__str__ 里带 real_url（含 appid=<KEY>）。
            # 上浮前统一脱敏，避免调用方的失败日志把天气密钥写进长期日志（P1-2）。
            # 脱敏函数在 services/weather.py（与天气侧共用一份），拿不到时宁可只留异常类型。
            detail = type(exc).__name__
            try:
                from .humanoid.services.weather import redact_secrets

                detail = redact_secrets(f"{type(exc).__name__}: {exc}")
            except Exception:
                pass
            raise RuntimeError(detail) from None

    def _sender(self, event: AstrMessageEvent) -> str:
        return str(event.get_sender_id())

    def _self_id(self, event: AstrMessageEvent) -> str:
        return str(event.get_self_id())

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        astrbot_admin = False
        checker = getattr(event, "is_admin", None)
        if callable(checker):
            try:
                astrbot_admin = bool(checker())
            except Exception:
                pass
        return self.engine.is_admin(self._sender(event), astrbot_admin)

    async def _core_for_event(self, event: AstrMessageEvent):
        cached = _event_extra(event, _CORE_EVENT_EXTRA, "__missing__")
        if cached != "__missing__":
            return cached if cached is not False else None
        role_id = self._self_id(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        source = getattr(self, "persona_source", None)
        persona = await source.persona_for_umo(umo) if source is not None and umo else None
        identity = persona_relation_identity(persona)
        if not identity:
            logger.info(f"{LOG_PREFIX} 会话人格未解析，拒绝创建 BOT 级实例（BOT {_mask_id(role_id)}）")
            _set_event_extra(event, _CORE_EVENT_EXTRA, False)
            return None
        name = str(getattr(persona, "name", "") or "")
        core = self.role_manager.get_or_create_for_persona(role_id, identity, name)
        source.note_umo(core.role_id, umo)
        self._known_roles.add(str(core.role_id))
        await source.persona_for_event(core.role_id, umo)
        legacy_owners = self.role_manager.persona_legacy_role_owners(identity)
        for old_role, old_umo in core.persona_legacy_sources().items():
            if not old_umo:
                continue
            old_persona = await source.persona_for_umo(old_umo, refresh=True)
            old_identity = persona_relation_identity(old_persona)
            if old_identity:
                old_name = str(getattr(old_persona, "name", "") or "")
                legacy_owners[old_role] = (old_identity, old_name)
                self.role_manager.get_or_create_for_persona(old_role, old_identity, old_name)
        core.bind_persona_relation(identity, name, legacy_owners, legacy_relation_key=legacy_persona_relation_identity(persona), user_id=self._sender(event))
        for owner_identity, _owner_name in legacy_owners.values():
            self.role_manager.finalize_persona_legacy(owner_identity)
        self.role_manager.finalize_persona_legacy(identity)
        _set_event_extra(event, _CORE_EVENT_EXTRA, core)
        return core

    def _core(self, event: AstrMessageEvent):
        role_id = self._self_id(event)
        canonical = self.role_manager.resolve_role_alias(role_id)
        return self.role_manager.get_existing(canonical) if canonical else None

    def _refresh_known_roles(self) -> None:
        """从已加载状态重置「见过的角色 id」集合（只在加载/重载后跑一次）。

        P2-08：原实现每条消息都直读 `StateStore.data["roles"]`（绕过 RoleScope 约定、
        且多一个数据访问入口）。角色集合在运行期只增不减（删角色后状态里会残留，
        旧实现同样会读到），所以一次性快照 + 创建时增长与旧语义一致。
        """
        known: set[str] = set()
        try:
            roles = (self._state_store.data or {}).get("roles") or {}
            for rid in roles:
                rid = str(rid or "")
                if rid:
                    known.add(rid)
        except Exception:
            known = set()
        self._known_roles = known

    # -------------------- 用户指令 --------------------

    # -------------------- 指令 --------------------
    #
    # 以前 18 个全挂在 `@command_group("拟人")` 下面，于是全都得打 `/拟人 XXX`。
    # 有使用者反馈这比早期版本难用——早期就是直接 `/状态`。
    #
    # 现在分成两层：
    #   · **所有人能用的 10 个走顶层**，恢复成 `/你的状态`、`/查看日程`、`/拟人帮助`…
    #     不带任何前缀。
    #   · **管理员的 13 个留在「拟人」组里**（`/拟人 设置`），它们本来就不该随手可用，
    #     多一层前缀反而是好事。
    #
    # 当初担心过「三个同名 `@command_group` 会不会互相覆盖」，所以才把所有指令塞进
    # 一个组里。改完之后**只剩一个组**，那个顾虑不存在了。

    @filter.command_group("拟人")
    def humanoid_group(self):
        """拟人生活伴侣 · 管理员指令（都要 /拟人 前缀）

        改配置：时间 / 参照名称 / 诊断 / 设置 / 重载
        看角色：角色（列出所有身份档案，含面板「预置角色QQ」里预置的异机号）
        动数据：重置日程 / 日程打断 / 日程继续 / 重置状态 / 重置情绪 / 设置好感度 / 批量好感度 / 查看昵称 / 清除自动称呼
        查状态不用前缀：/你的状态 /好感度 /情绪详情 /情绪日志 /查看日程 /心事 /成长 /时间 /叫我 /拟人帮助
        """

    # 每条指令的参数都从 event.message_str 自己解析（支持中文空格与多词值）；签名里
    # 那几个带默认值的参数只为让指令树和文档显示真实参数名，缺省时框架传默认值，
    # 不影响行为——真正的解析仍在函数体里。
    @filter.command("你的状态")
    @_persona_core_required
    async def cmd_status(self, event: AstrMessageEvent):
        """用法：/你的状态（精力、身体轴、生理、天气、日程、关系、注意力）"""
        core = await self._core_for_event(event)
        # 群聊里 `status_lines` 会隐掉私密段，
        # 面板也不该有那一屏（用户明确要求群里一句话都不许露）。
        yield event.plain_result(_clip_text("\n".join(
            core.status_lines(self._sender(event), is_group=not _is_private_chat(event))
        )))

    @filter.command("好感度")
    @_persona_core_required
    async def cmd_mood(self, event: AstrMessageEvent, argument: str = "") -> AsyncGenerator[object, None]:
        """用法：/好感度（你的情绪档案）；/好感度 排行榜 看所有人的排名（管理员）"""
        if not self._config.mood_enabled:
            yield event.plain_result("情绪系统未开启。")
            return
        argument = _arg_after(event.message_str, "好感度")
        if argument in ("排行榜", "排行", "排名", "榜"):
            if not self._is_admin(event):
                yield event.plain_result(NO_PERMISSION)
                return
            core = await self._core_for_event(event)
            yield event.plain_result(_clip_text(self.engine.affection_ranking_text(core)))
            return
        core = await self._core_for_event(event)
        yield event.plain_result(
            core.mood.profile_text(self._sender(event))
        )

    @filter.command("情绪详情")
    @_persona_core_required
    async def cmd_mood_detail(self, event: AstrMessageEvent) -> AsyncGenerator[object, None]:
        """用法：/情绪详情（含基线值与交互轮次）"""
        if not self._config.mood_enabled:
            yield event.plain_result("情绪系统未开启。")
            return
        core = await self._core_for_event(event)
        yield event.plain_result(
            core.mood.profile_text(self._sender(event), detailed=True)
        )

    @filter.command("情绪日志")
    @_persona_core_required
    async def cmd_mood_log(self, event: AstrMessageEvent):
        """用法：/情绪日志（最近的情绪波动记录）"""
        if not self._config.mood_log_enabled:
            yield event.plain_result("❌ 情绪日志未启用。")
            return
        core = await self._core_for_event(event)
        yield event.plain_result(_clip_text(core.mood.logs_text(self._sender(event))))

    @filter.command("查看日程")
    @_persona_core_required
    async def cmd_view_schedule(self, event: AstrMessageEvent):
        """用法：/查看日程（她今天已经过出来的日程）"""
        core = await self._core_for_event(event)
        yield event.plain_result(_clip_text(core.schedule_text()))

    @filter.command("成长")
    @_persona_core_required
    async def cmd_growth(self, event: AstrMessageEvent):
        """用法：/成长（认识多久、关系阶段、聊过多少轮、好感、情绪事件、心事）"""
        core = await self._core_for_event(event)
        yield event.plain_result(_clip_text(core.growth_panel(self._sender(event))))

    @filter.command("心事")
    @_persona_core_required
    async def cmd_psyche(self, event: AstrMessageEvent):
        """用法：/心事（她惦记什么、缺什么、此刻在想什么）"""
        core = await self._core_for_event(event)
        yield event.plain_result(_clip_text(core.psyche_panel(self._sender(event))))

    @humanoid_group.command("黑话")
    @_persona_core_required
    async def cmd_jargon(self, event: AstrMessageEvent):
        """用法：/拟人 黑话（看群黑话词库）；/拟人 黑话 教 <词> <含义>；/拟人 黑话 删 <词>"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        core = await self._core_for_event(event)
        store = getattr(core, "jargon", None)
        if store is None:
            yield event.plain_result("黑话词库没有启用。")
            return
        arg = _arg_after(event.message_str, "拟人 黑话", "拟人黑话", "黑话").strip()
        if arg == "教" or arg.startswith("教 "):
            parts = arg[1:].strip().split(None, 1)
            if len(parts) < 2:
                yield event.plain_result("用法：/黑话 教 <词> <含义>")
                return
            ok = store.add(parts[0], parts[1])
            yield event.plain_result("记下了。" if ok else "没记住，词和含义都不能空。")
            return
        if arg == "删" or arg.startswith("删 "):
            ok = store.remove(arg[1:].strip())
            yield event.plain_result("删掉了。" if ok else "词库里没有这个词。")
            return
        rows = store.terms_list(limit=20)
        summary = store.summary()
        lines = [
            f"群黑话：生效 {summary['active']} 条，待释义 {summary['queued']} 条，候选 {summary['candidates']} 个"
        ]
        for row in rows:
            lines.append(f"- {row.get('term')}：{row.get('meaning')}")
        if not rows:
            lines.append("（还没有生效的词）")
        lines.append("用法：/黑话 教 <词> <含义>；/黑话 删 <词>")
        yield event.plain_result(_clip_text("\n".join(lines)))

    @humanoid_group.command("表达")
    @_persona_core_required
    async def cmd_style(self, event: AstrMessageEvent):
        """用法：/拟人 表达（看表达偏好）；/拟人 表达 采用 <编号>；/拟人 表达 删 <编号>"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        core = await self._core_for_event(event)
        store = getattr(core, "style", None)
        if store is None:
            yield event.plain_result("表达偏好没有启用。")
            return
        arg = _arg_after(event.message_str, "拟人 表达", "拟人表达", "表达").strip()
        if arg == "采用" or arg.startswith("采用 ") or arg == "删" or arg.startswith("删 "):
            action = arg[:2]
            item_id = arg[2:].strip()
            if action == "采用":
                row = store.approve(item_id)
                yield event.plain_result(
                    f"已采用：{row.get('text')}" if row else "没找到这个编号。"
                )
            else:
                ok = store.remove(item_id)
                yield event.plain_result("删掉了。" if ok else "没找到这个编号。")
            return
        rows = store.list_items()
        lines = []
        for row in rows[:20]:
            mark = {"active": "已生效", "review": "待采用", "retired": "已删除"}.get(
                str(row.get("status")), str(row.get("status"))
            )
            lines.append(f"[{row.get('id')}] {mark} {row.get('text')}")
        if not lines:
            lines.append("（还没有学到表达偏好）")
        lines.append("用法：/表达 采用 <编号>；/表达 删 <编号>")
        yield event.plain_result(_clip_text("\n".join(lines)))

    # -------------------- 个人主体层（v3.1.66）--------------------
    #
    # 为什么面板要现在就加：自我认知、目标、经历都是慢变量，用户没法从聊天里
    # 直接看出她到底有没有长出来。没有查看与修正入口，写着写着就会变成「数据在长、
    # 人没活」。面板是人工闸门，不参与每轮上下文。

    @humanoid_group.command("自我")
    @_persona_core_required
    async def cmd_self_model(self, event: AstrMessageEvent, argument: str = ""):
        """用法：/拟人 自我；/拟人 自我 修正 <编号> <新说法>；/拟人 自我 撤销 <编号>"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        argument = _arg_after(
            str(getattr(event, "message_str", "") or ""), "拟人 自我", "拟人自我"
        )
        parts = argument.replace("：", " ").split(None, 2)
        action = parts[0] if parts else ""
        core = await self._core_for_event(event)
        if not action:
            yield event.plain_result(_clip_text(core.self_panel()))
            return
        if action in ("修正", "改"):
            if len(parts) < 3:
                yield event.plain_result("用法：/拟人 自我 修正 <编号> <新的说法>（编号看 /拟人 自我）")
                return
            yield event.plain_result(_clip_text(core.self_correct(parts[1], parts[2])))
            return
        if action in ("撤销", "删", "不要了"):
            if len(parts) < 2:
                yield event.plain_result("用法：/拟人 自我 撤销 <编号>")
                return
            yield event.plain_result(_clip_text(core.self_retire(parts[1])))
            return
        yield event.plain_result(
            "不认识这个动作。用法：/拟人 自我；/拟人 自我 修正 <编号> <新说法>；"
            "/拟人 自我 撤销 <编号>"
        )

    @humanoid_group.command("目标")
    @_persona_core_required
    async def cmd_goals(self, event: AstrMessageEvent, argument: str = ""):
        """用法：/拟人 目标；/拟人 目标 改 <编号> <0-100>；/拟人 目标 停 <编号>；/拟人 目标 续 <编号>"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        argument = _arg_after(
            str(getattr(event, "message_str", "") or ""), "拟人 目标", "拟人目标"
        )
        parts = argument.replace("：", " ").split(None, 2)
        action = parts[0] if parts else ""
        core = await self._core_for_event(event)
        if not action:
            yield event.plain_result(_clip_text(core.goals_panel()))
            return
        if action in ("改", "进度"):
            if len(parts) < 3:
                yield event.plain_result("用法：/拟人 目标 改 <编号> <0-100>")
                return
            try:
                value = float(parts[2].replace("%", "").strip())
            except (TypeError, ValueError):
                yield event.plain_result("进度要写数字（0-100），例：/拟人 目标 改 ab12cd 40")
                return
            value = max(0.0, min(100.0, value))
            yield event.plain_result(_clip_text(core.goal_update(parts[1], progress=value)))
            return
        if action in ("停", "暂停"):
            if len(parts) < 2:
                yield event.plain_result("用法：/拟人 目标 停 <编号>")
                return
            yield event.plain_result(
                _clip_text(core.goal_update(parts[1], status="paused"))
            )
            return
        if action in ("续", "恢复"):
            if len(parts) < 2:
                yield event.plain_result("用法：/拟人 目标 续 <编号>")
                return
            yield event.plain_result(
                _clip_text(core.goal_update(parts[1], status="active"))
            )
            return
        yield event.plain_result(
            "不认识这个动作。用法：/拟人 目标；/拟人 目标 改 <编号> <0-100>；"
            "/拟人 目标 停 <编号>；/拟人 目标 续 <编号>"
        )

    @humanoid_group.command("经历")
    @_persona_core_required
    async def cmd_experience(self, event: AstrMessageEvent, argument: str = ""):
        """用法：/拟人 经历（最近她记着的事，可写条数）；/拟人 经历 30"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        argument = _arg_after(
            str(getattr(event, "message_str", "") or ""), "拟人 经历", "拟人经历"
        )
        limit = 14
        if argument:
            try:
                limit = max(3, min(60, int(argument.split()[0])))
            except (TypeError, ValueError, IndexError):
                limit = 14
        core = await self._core_for_event(event)
        yield event.plain_result(_clip_text(core.experience_panel(limit=limit)))

    @humanoid_group.command("决策")
    @_persona_core_required
    async def cmd_decisions(self, event: AstrMessageEvent, argument: str = ""):
        """用法：/拟人 决策（她做过的选择、当时的理由与后来的实情）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        argument = _arg_after(
            str(getattr(event, "message_str", "") or ""), "拟人 决策", "拟人决策"
        )
        limit = 10
        if argument:
            try:
                limit = max(3, min(40, int(argument.split()[0])))
            except (TypeError, ValueError, IndexError):
                limit = 10
        core = await self._core_for_event(event)
        yield event.plain_result(_clip_text(core.decisions_panel(limit=limit)))

    @filter.command("时间")
    @_persona_core_required
    async def cmd_time(self, event: AstrMessageEvent, city: str = ""):
        """用法：/时间 大阪（查那个城市现在几点）；不带城市就用她所在的城市"""
        # 默认用当前 bot 的生效城市（含角色级时区覆盖），而不是全局配置：
        # 两个机器人各自「/时间」得到的是各自城市的时间。
        city = _arg_after(event.message_str, "时间") or (await self._core_for_event(event)).clock.city
        if not city:
            yield event.plain_result("请指定城市名，或在配置中设置默认时区城市。")
            return
        text = self.engine.city_time_text(city)
        if text is None:
            yield event.plain_result(f"暂不支持 {city}")
        else:
            yield event.plain_result(text)

    @filter.command("叫我")
    @_persona_core_required
    async def cmd_set_nickname(self, event: AstrMessageEvent, nickname: str = ""):
        """用法：/叫我 小灵（设她对你的称呼，最多 32 字）"""
        nickname = _arg_after(event.message_str, "叫我")
        core = await self._core_for_event(event)
        user_id = self._sender(event)
        # 指令入口是同步的，`_core` 只能读人格缓存；冷缓存时它不绑定人格，称呼会写进
        # 本角色桶，而后续消息按人格桶读写，两边不是同一条记录。这里在写之前按这条
        # 消息的真实会话解析一次，确保称呼落在正在使用的人格作用域里。
        try:
            source = getattr(core, "persona_source", None)
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if source is not None and umo:
                persona = await source.persona_for_event(core.role_id, umo)
                identity = persona_relation_identity(persona)
                if identity:
                    core.bind_persona_relation(
                        identity,
                        getattr(persona, "name", "") or "",
                        legacy_relation_key=legacy_persona_relation_identity(persona),
                        user_id=user_id,
                    )
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} 称呼写入前人格解析失败，按当前作用域保存: {exc}")
        if not nickname:
            current = core.mood.nickname(user_id)
            if current:
                source = "你自己设的" if core.mood.nickname_source(user_id) == "user" else "AI 自动认的"
                yield event.plain_result(
                    f"现在叫你「{current}」（{source}）。要改就写：/叫我 新称呼"
                )
                return
            yield event.plain_result("用法：/叫我 昵称")
            return
        if len(nickname) > 32:
            yield event.plain_result("昵称太长了（最多 32 字）")
            return
        # 这个名字会被拼进上下文（`对TA的称呼是「…」`），所以在入口就按同一套白名单清洗。
        # 原来只查长度：填个带换行或「」的昵称能闭合注入里的引号，而且此后**每一轮**都生效。
        # 清洗结果与原输入不同时明说一句，别让用户以为存进去的是他写的那个。
        from .humanoid.prompt_builder import sanitize_name

        cleaned = sanitize_name(nickname)
        if not cleaned:
            yield event.plain_result(
                "这个称呼用不了：请只用字母、数字、汉字（可带 - . 空格与表情），"
                "不要带引号、换行，也不要含「你 / 她 / TA」这类代词。"
            )
            return
        core.mood.set_nickname(user_id, cleaned, src="user")
        if cleaned != nickname.strip():
            yield event.plain_result(f"✅ 记住了，以后叫你：{cleaned}（已去掉称呼里不能用的字符）")
        else:
            yield event.plain_result(f"✅ 记住了，以后叫你：{cleaned}")

    @humanoid_group.command("参照名称")
    @_persona_core_required
    async def cmd_set_char_name(self, event: AstrMessageEvent, name: str = ""):
        """用法：/拟人 参照名称 小雨（写「清除」恢复跟随人设，最多 24 字）"""
        # 注入里不写「她」而写这个名字：模型在 system_prompt 里认「你叫XX」，
        # 于是「小雨今天有点堵」它当成自己说的话，「她今天有点堵」它当成在转述别人的事。
        # 名字先用管理员设的（这里），没设才跟随人设。
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        value = _arg_after(event.message_str, "参照名称")
        core = await self._core_for_event(event)
        if not value:
            current = core.char_name()
            yield event.plain_result(
                f"当前参照名称：{current or '（未设定）'}"
                + "\n（没设时自动跟用人设里的名字；写「/拟人 参照名称 清除」可以去掉设定）"
            )
            return
        if value in ("清除", "默认", "跟随", "跟随人设", "无"):
            core.set_char_name("")
            yield event.plain_result("✅ 已清除，之后跟随人设里的名字")
            return
        if len(value) > 24:
            yield event.plain_result("名字太长了，24 个字以内。")
            return
        # 这个名字会被拼进**每一轮**的 system_prompt（`prompt_builder.build_framing`
        # 里 `role = f"「{who}」"`），所以必须和 /叫我 同一套白名单清洗：原来只查
        # 长度与「她/你/TA」，带换行、「」、引号、控制字符的名字能闭合引号并另起一行，
        # 此后每一轮请求都生效。
        from .humanoid.prompt_builder import sanitize_name

        cleaned = sanitize_name(value)
        if not cleaned:
            yield event.plain_result(
                "这个名字用不了：请只用字母、数字、汉字（可带 - . 空格与表情），"
                "不要带引号、换行，也不要含「她 / 你 / TA」这类代词。"
            )
            return
        core.set_char_name(cleaned)
        if cleaned != value.strip():
            yield event.plain_result(
                f"✅ 参照名称已设为「{cleaned}」（已去掉名字里不能用的字符），"
                "注入里会用这个名字称呼她。"
            )
        else:
            yield event.plain_result(f"✅ 参照名称已设为「{cleaned}」，注入里会用这个名字称呼她。")

    @filter.command("拟人帮助")
    async def cmd_help(self, event: AstrMessageEvent):
        """用法：/拟人帮助（列出全部指令和用法）"""
        yield event.plain_result(HELP_TEXT)

    # -------------------- 管理员指令 --------------------

    @humanoid_group.command("角色")
    async def cmd_roles(self, event: AstrMessageEvent, argument: str = ""):
        """用法：/角色（列出所有角色档案，含面板预置但还没说过话的号）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        argument = _arg_after(event.message_str, "角色").strip()
        instances = {str(core.role_id): core for core in self.role_manager.get_all()}


        failed_getter = getattr(self.role_manager, "failed_roles", None)
        try:
            failed = set(failed_getter() or ()) if callable(failed_getter) else set()
        except Exception:  # noqa: BLE001 - 只是诊断性输出
            failed = set()
        ordered: list[str] = []


        canonical_ids = [rid for rid in instances if str(rid).startswith("persona-id:")]
        for rid in canonical_ids:
            rid = str(rid or "").strip()
            if rid and rid not in ordered:
                ordered.append(rid)
        if argument:
            if argument not in ordered:
                yield event.plain_result(
                    f"没有这个角色：{argument}（/角色 看全部，面板「预置角色QQ」里加）"
                )
                return
            ordered = [argument]
        if not ordered:
            yield event.plain_result("还没有已解析人格的 Core 实例。")
            return
        lines = ["【角色档案】"]
        for rid in ordered:
            route_info_getter = getattr(self.role_manager, "persona_route_info", None)
            route_info = route_info_getter(rid) if callable(route_info_getter) else {}
            if route_info.get("ambiguous"):
                lines.append(f"- BOT {rid}：人格归属冲突，拒绝路由（{', '.join(route_info.get('identities', []))}）")
                continue
            resolver = getattr(self.role_manager, "resolve_role_alias", None)
            target = resolver(rid) if callable(resolver) else rid
            core = instances.get(target) if target is not None else None
            if core is None:
                lines.append(f"- {rid}：已预置，等她第一次说话（或重载插件）才建实例")
                continue
            state = "启动失败，稍后重试" if str(target) in failed else "运行中"
            if route_info:
                label = route_info.get("name") or route_info.get("identity") or "未命名人格"
                lines.append(f"- 实例 {target}（人格：{label}）：{state}")
            else:
                lines.append(f"- {rid}：{state}")
        yield event.plain_result(_clip_text(chr(10).join(lines)))

    @humanoid_group.command("旧桶")
    async def cmd_legacy_buckets(self, event: AstrMessageEvent):
        """管理员查看尚未安全合并的旧 BOT 状态桶。"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        inventory = self.role_manager.legacy_role_inventory()
        if not inventory:
            yield event.plain_result("没有待盘点的旧 BOT 桶。")
            return
        lines = ["【旧 BOT 状态桶】以下数据未删除；冲突字段仍保留在原桶："]
        for row in inventory:
            personas = ",".join(row["personas"]) or "未归属"
            details = []
            if row["self_fields"]:
                details.append("self=" + ",".join(row["self_fields"]))
            if row["user_count"]:
                details.append("users=" + str(row["user_count"]))
            if row["conflicts"]:
                details.append("冲突=" + ",".join(row["conflicts"]))
            lines.append("- " + str(row["role_id"]) + " → " + personas + ("；" + "；".join(details) if details else "；空桶"))
        yield event.plain_result(_clip_text(chr(10).join(lines)))

    @humanoid_group.command("诊断")
    @_persona_core_required
    async def cmd_diagnose(self, event: AstrMessageEvent):
        """用法：/拟人 诊断（模型链、时区、上下文大小、状态文件、冷却状态）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        # 诊断是唯一的排查入口，它自己报错等于把用户挡在门外（signals 的 age 为 None
        # 曾让 `f"{None:.0f}"` 抛 TypeError 一路冒到这里）。整条包一层兜底。
        try:
            core = await self._core_for_event(event)
            text = self.engine.diagnostics_text(core)
        except Exception as exc:  # noqa: BLE001 - 兜底就是为了诊断页还能打开
            logger.warning(f"{LOG_PREFIX} 诊断生成失败: {exc}")
            text = f"⚠ 诊断生成失败：{type(exc).__name__}: {exc}"
        # 配置整体退回默认值时，报告最上面必须写明——否则用户看到的城市/模型链/开关
        # 全是出厂值，却以为是自己在面板上配的那份（ConfigBox.load_error 以前没人读）。
        banner = config_error_banner(self._config_box.load_error)
        if banner:
            text = "\n".join(banner) + "\n" + text
        # 诊断项会越加越多（每加一个子系统就多几行），同样要压到一条消息能发出去。
        # v3.1.41：它自己的预算比别的指令宽（见 DIAGNOSTICS_OUTPUT_CHARS）。
        clipped = _clip_text(text, DIAGNOSTICS_OUTPUT_CHARS)
        # 长报告走 AstrBot 官方的文转图（issue #11 第 2 条）：上千字的纯文本在 QQ 上
        # 要翻好几屏，还容易被 `_clip_text` 截掉尾巴。渲染服务没配/挂了就回落纯文本
        # ——诊断是唯一的排查入口，绝不能因为它自己打不开。
        if len(clipped) >= DIAGNOSTICS_T2I_THRESHOLD:
            images: list[str] = []
            rendered = True
            for page in _diagnostics_pages(clipped):
                try:
                    url = await self.text_to_image(
                        page, return_url=True, umo=event.unified_msg_origin
                    )
                except Exception as exc:  # noqa: BLE001 - 渲染失败必须回落
                    logger.warning(f"{LOG_PREFIX} 诊断转图失败，回落纯文本: {exc}")
                    rendered = False
                    break
                if not url:
                    rendered = False
                    break
                images.append(url)
            if rendered and images:
                for url in images:
                    yield event.image_result(url)
                return
        yield event.plain_result(clipped)

    # 面板上 89 项、AstrBot 又不支持分组，改一个城市要翻半天。这一条命令只管常用那几项，
    # 进阶项仍然去面板改——两边改的是同一份配置文件。
    SETTINGS_ALIASES = {
        "城市": "timezone_city",
        "所在地": "timezone_city",
        "人设": "schedule_use_persona",
        "日程人设": "schedule_use_persona",
        "模型日程": "use_llm_schedule",
        "偏好": "schedule_prompt_extra",
        "间隔": "schedule_min_interval_minutes",
        "调用间隔": "schedule_min_interval_minutes",
        "静默": "llm_idle_silence_minutes",
        "空闲静默": "llm_idle_silence_minutes",
        "预算": "llm_daily_call_budget",
        "日预算": "llm_daily_call_budget",
        "上下文": "inject_activity_context",
        "环境": "environment_mode",
        "穿搭": "__outfit__",
        "衣服": "__outfit__",
        "穿着": "__outfit__",
        "管理员": "admin_qq",
        "调试": "debug_mode",
    }

    @humanoid_group.command("时间")
    @_persona_core_required
    async def cmd_set_city(self, event: AstrMessageEvent, city: str = ""):
        """用法：/拟人 时间 大阪（改她所在的城市，只影响当前这个 bot；写「默认」跟随全局）"""
        # 与顶层 /时间 城市 分工：那条谁都能用、只是查别处的时间；
        # 这条是管理员改她的城市（决定作息、天气、季节）。
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        value = _arg_after(event.message_str or "", "拟人 时间", "拟人时间").strip()
        core = await self._core_for_event(event)
        if not value:
            effective = core.clock.city or "（未定）"
            override = str(core.scope.get_self("tz_city_override", "") or "")
            tag = "当前 bot 单独设" if override else "跟随全局"
            yield event.plain_result(
                f"她所在的城市：{effective}（{tag}）\n"
                "用法：/拟人 时间 大阪（只改当前这个机器人）；"
                "写「/拟人 时间 默认」可取消单独设置、回到跟随全局。"
            )
            return
        effective = core.set_city_override(value)
        follow = str(core.scope.get_self("tz_city_override", "") or "")
        if follow:
            yield event.plain_result(
                f"✅ 当前机器人的城市已单独设为 {effective!r}（只影响这个 bot，其他机器人不变）。"
            )
        else:
            yield event.plain_result(
                f"✅ 已取消当前机器人的单独城市，回到跟随全局配置（{effective!r}）。"
            )

    @humanoid_group.command("设置")
    @_persona_core_required
    async def cmd_settings(self, event: AstrMessageEvent, item: str = ""):
        """用法：/拟人 设置 看常用项；/拟人 设置 城市 大阪 改一项，立即生效"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        raw = event.message_str or ""
        argument = _arg_after(raw, "拟人 设置", "拟人设置")
        core = await self._core_for_event(event)
        if not argument:
            yield event.plain_result(_clip_text(self._settings_summary(core)))
            return
        parts = argument.replace("=", " ").replace("：", " ").split(None, 1)
        key_word = parts[0] if parts else ""
        value = parts[1].strip() if len(parts) > 1 else ""
        key = self.SETTINGS_ALIASES.get(key_word)
        if not key:
            yield event.plain_result(
                "不认识这一项。能改的：" + "、".join(self.SETTINGS_ALIASES)
                + "\n例：/拟人 设置 城市 大阪"
            )
            return
        # 城市按机器人分离：写当前这个 bot 自己的覆盖，不动全局配置。
        # 两个机器人各发各的 /拟人 设置 城市，互不影响（以前共一份全局，改一个另一个也变）。
        if key == "timezone_city":
            if not value:
                yield event.plain_result(
                    "用法：/拟人 设置 城市 大阪（只改当前这个机器人）；"
                    "写「/拟人 设置 城市 默认」可取消单独设置、回到跟随全局。"
                )
                return
            effective = core.set_city_override(value)
            follow = str(core.scope.get_self("tz_city_override", "") or "")
            if follow:
                yield event.plain_result(
                    f"✅ 当前机器人的城市已单独设为 {effective!r}（只影响这个 bot，其他机器人不变）。"
                )
            else:
                yield event.plain_result(
                    f"✅ 已取消当前机器人的单独城市，回到跟随全局配置（{effective!r}）。"
                )
            return
        # 穿搭按机器人分离：写当前这个 bot 自己的覆盖（与城市同一套做法）。
        if key == "__outfit__":
            if not value:
                cur = core.outfit_override() or "（自动：按人设判物种）"
                yield event.plain_result(
                    f"当前穿搭：{cur}\n"
                    "用法：/拟人 设置 穿搭 白色连衣裙（只改当前这个机器人）；"
                    "写「/拟人 设置 穿搭 自动」可取消，回到按人设自动判。"
                )
                return
            effective = core.set_outfit_override(value)
            if effective:
                yield event.plain_result(f"✅ 当前机器人的穿搭已单独设为：{effective}")
            else:
                yield event.plain_result("✅ 已取消单独穿搭，回到按人设自动判。")
            return
        raw_config = self._config_box.raw
        if not isinstance(raw_config, dict):
            yield event.plain_result("配置不是可写的字典，这次没改。请去面板里改。")
            return
        current = raw_config.get(key)
        if not value:
            yield event.plain_result(
                f"「{key_word}」现在是 {current!r}；要改就写：/拟人 设置 {key_word} 新值"
            )
            return
        new_value = _coerce_setting(key, value, current)
        if new_value is None:
            limits = INT_SETTING_RANGES.get(key)
            extra = f"（合法范围 {limits[0]}~{limits[1]}）" if limits is not None else ""
            yield event.plain_result(
                f"「{value}」不是这一项能接受的值{extra}。当前值：{current!r}"
            )
            return
        # 间隔是 min≤max 的一对，而这一条只写 min：越过上限会造出 120~60 的倒置区间。
        if key == "schedule_min_interval_minutes":
            limit = _interval_conflict(new_value, raw_config.get("schedule_max_interval_minutes"))
            if limit is not None:
                yield event.plain_result(
                    f"间隔下限不能大于上限（当前上限 {limit} 分钟）。"
                    f"先写「/拟人 设置 间隔 {limit}」，或去面板把「间隔上限」改大。"
                )
                return
        raw_config[key] = new_value
        saved = True
        save = getattr(raw_config, "save_config", None)
        if callable(save):
            try:
                save()
            except Exception as exc:
                saved = False
                logger.warning(f"{LOG_PREFIX} 设置写回失败: {exc}")
        # 所有服务都拿 `lambda: box()` 读配置，换掉内部实例就全链路生效，不用逐个通知角色。
        self._config_box.reload()
        # 回执报**生效值**而不是用户输入：解析层会钳制/退回默认值，报原话会让
        # 「回执说 -1、实际 0」这类不一致再出现（设置项与生效值必须是同一个数）。
        effective = getattr(self._config, key, new_value)
        yield event.plain_result(
            f"✅ {key_word} 已设为 {effective!r}"
            + ("（未能写入配置文件，重启后会回到旧值）" if not saved else "")
        )

    def _settings_summary(self, core=None) -> str:
        cfg = self._config
        lines = [f"⚙️ 常用设置（共 {len(HumanoidConfig.__dataclass_fields__)} 项，其余标了【进阶】，在面板里改）"]
        # 城市是每个机器人独立的：优先显示当前 bot 生效城市，并标明是否单独设。
        if core is not None:
            override = str(core.scope.get_self("tz_city_override", "") or "")
            effective = core.clock.city or "（未定）"
            tag = "当前 bot 单独设" if override else f"跟随全局 {cfg.timezone_city or '（未定）'}"
            lines.append(f"- 城市：{effective}（{tag}）　→ /拟人 时间 大阪")
        else:
            lines.append(f"- 城市（全局默认）：{cfg.timezone_city or '（未定）'}　→ /拟人 时间 大阪")
        lines.append(f"- 日程用人设：{'开' if cfg.schedule_use_persona else '关'}　→ /拟人 设置 人设 开")
        lines.append(f"- 大模型日程：{'开' if cfg.use_llm_schedule else '关'}（当前片段通常保持至自然结束；饥饿优先下一清醒槽，睡眠压力或明确打断除外；旧随机重排参数不生效）")
        _lo = cfg.schedule_min_interval_minutes
        _hi = cfg.schedule_max_interval_minutes
        _gap = f"{_lo}~{_hi} 分钟随机" if _hi > _lo else f"{_lo} 分钟"
        lines.append(
            f"- 调用节流：间隔 {_gap}"
            f"，空闲 {cfg.llm_idle_silence_minutes} 分钟静默"
            f"，今日已用 {self.call_gate.used_today}/"
            f"{cfg.llm_daily_call_budget or '不限'} 次（所有 bot 共享）"
            f"　→ /拟人 设置 间隔 30"
        )
        lines.append(f"- 日程额外偏好：{cfg.schedule_prompt_extra or '（空）'}")
        lines.append(f"- 上下文详略：{cfg.inject_activity_context}（medium/full/mood_only）")
        lines.append(f"- 参与环境：{cfg.environment_mode}（private/group/both）")
        if core is not None:
            oi = core.outfit_info()
            if oi.get("enabled"):
                lines.append(
                    f"- 穿搭：{oi.get('text') or '（不注入）'}（{oi.get('source')}）"
                    "　→ /拟人 设置 穿搭 白色连衣裙"
                )
            else:
                lines.append("- 穿搭：关　→ 面板里开 outfit_enabled")
        else:
            lines.append(
                f"- 穿搭：{'开' if cfg.outfit_enabled else '关'}"
                f"（手写预设：{cfg.outfit_preset or '（空，按人设自动判）'}）"
            )
        admins = "、".join(cfg.admin_qq) if cfg.admin_qq else "（未设，靠 AstrBot 全局 admins_id）"
        lines.append(f"- 管理员：{admins}")
        lines.append(f"- 调试日志：{'开' if cfg.debug_mode else '关'}")
        lines.append("改完立即生效；进阶项用 /拟人 重载 刷新。")
        return "\n".join(lines)

    def _reload_config(self) -> dict:
        """重载配置：能读盘就从盘上读（P2-11），返回一段可自查的来源信息。

        AstrBot 的插件配置对象是 AstrBotConfig（dict 子类，带 config_path）：面板保存
        改的就是这份内存对象并同步 save_config() 到 config_path，所以正常路径下
        内存与磁盘一致，ConfigBox.reload() 重解析内存 dict 就够了。但**用户直接手改
        配置文件**时内存不会变，回执说「已重载」而改动不生效——这就是 P2-11。这里先从
        config_path 读回磁盘 JSON，再**原地**更新同一个配置对象：

        * 必须原地 clear/update，不能把 raw 换成普通 dict —— 换了之后 /拟人 设置 的
          save_config() 会静默消失（回执说已保存、实际写不进文件）；
        * 读盘失败（文件被占用/JSON 坏/没有 config_path）就退回内存重解析，并在回执里
          说清「面板改动会同步到内存，手改文件请重启/重载插件」，不再假装成功。
        """
        info = {"source": "memory", "path": "", "error": "", "mtime": ""}
        raw = self._config_box.raw
        config_path = getattr(raw, "config_path", None) if raw is not None else None
        if isinstance(config_path, str) and config_path:
            info["path"] = config_path
            try:
                data = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("配置文件顶层不是对象")
                if isinstance(raw, dict):
                    raw.clear()
                    raw.update(data)
                info["source"] = "disk"
                try:
                    info["mtime"] = time.strftime(
                        "%Y-%m-%d %H:%M:%S",
                        time.localtime(Path(config_path).stat().st_mtime),
                    )
                except Exception:
                    info["mtime"] = ""
            except FileNotFoundError:
                info["error"] = "配置文件不存在"
            except Exception as exc:
                info["error"] = f"{type(exc).__name__}: {exc}"
        self._config_box.reload()
        return info

    @humanoid_group.command("重载")
    async def cmd_reload(self, event: AstrMessageEvent):
        """用法：/拟人 重载（重新读配置文件，不用重启插件）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        info = self._reload_config()
        self._input_state.configure(
            getattr(self._config, "input_state_min_interval_seconds", 0.0),
            getattr(self._config, "input_state_interval_seconds", 0.5),
            getattr(self._config, "input_state_timeout_seconds", 120.0),
            max_frames=getattr(self._config, "input_state_max_frames", 0),
        )
        lines = [
            f"✅ 配置已重载。当前注入档位：{self._config.inject_activity_context}"
        ]
        if info["source"] == "disk":
            detail = f"来源：配置文件 {info['path']}"
            if info["mtime"]:
                detail += f"（修改时间 {info['mtime']}）"
            lines.append(detail + "，已按磁盘内容重新解析。")
        elif info["error"]:
            lines.append(
                "⚠ 读取配置文件失败，本次按内存里的配置重解析："
                f"{info['error']}。"
                "面板保存会同步到内存；如果你手改了磁盘文件，请重启/重载插件再试。"
            )
        else:
            lines.append(
                "（当前配置对象没有 config_path，只能按内存配置重解析：面板改动需重启/重载插件。）"
            )
        if self._config_box.load_error:
            lines.append(f"⚠ 配置解析失败，已整体退回默认值：{self._config_box.load_error}")
        lines.append("自查：/拟人 诊断 顶部会显示配置解析错误；上面一行是本次读取的配置文件。")
        yield event.plain_result("\n".join(lines))

    @humanoid_group.command("重置日程")
    @_persona_core_required
    async def cmd_reset_schedule(self, event: AstrMessageEvent):
        """用法：/拟人 重置日程（立刻重排当前这一段，绕过冷却）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        if not self._config.use_llm_schedule:
            yield event.plain_result("⚠️ 未启用大模型日程。")
            return
        core = await self._core_for_event(event)
        yield event.plain_result("⏳ 正在决定下一段…")
        changed = await core.schedule.ensure_fresh(force=True, ignore_cooldown=True)
        if changed:
            if core.schedule.source == "llm":
                activity = core.schedule.current_activity()
                what = activity.get("name", "")
                until = activity.get("expected_end", "")
                detail = f"：{what}（到 {until}）" if what else ""
                yield event.plain_result(f"✅ 新的一段已排好{detail}。")
            else:
                yield event.plain_result("✅ 已按身体现排一段（模型不可用，可用 /拟人 诊断 查看配置）。")
        else:
            yield event.plain_result(
                f"❌ 生成失败：{core.schedule.last_error}（可用 /拟人 诊断 查看模型配置）"
            )

    @humanoid_group.command("日程打断")
    @_persona_core_required
    async def cmd_schedule_interrupt(self, event: AstrMessageEvent):
        """用法：/拟人 日程打断（让她放下手上的事，换一件做）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        if not self._config.use_llm_schedule:
            yield event.plain_result("⚠️ 未启用大模型日程，无法「打断换一件」。")
            return
        core = await self._core_for_event(event)
        try:
            queued = bool(core.schedule.interrupt_now())
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 日程打断失败: {exc}")
            yield event.plain_result(f"❌ 打断失败：{exc}")
            return
        if queued:
            yield event.plain_result("✅ 已让她停下手上的事，正在决定换成什么（稍等几秒再 /查看日程）。")
        else:
            yield event.plain_result(
                "⏳ 这会儿已经有一轮日程生成在跑了，等它落定再看 /查看日程。"
            )

    @humanoid_group.command("日程继续")
    @_persona_core_required
    async def cmd_schedule_continue(self, event: AstrMessageEvent):
        """用法：/拟人 日程继续（把手上这件事往后延长，不重新生成）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        core = await self._core_for_event(event)
        try:
            extended = core.schedule.continue_now()
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 日程继续失败: {exc}")
            yield event.plain_result(f"❌ 继续失败：{exc}")
            return
        if not extended:
            yield event.plain_result("❌ 这会儿没有正在做的事可以接着做（或已到当日上限）。")
            return
        activity = core.schedule.current_activity()
        what = activity.get("name", "")
        until = activity.get("expected_end", "")
        detail = f"：{what}（到 {until}）" if what else ""
        yield event.plain_result(f"✅ 让她接着做下去了{detail}。")

    @humanoid_group.command("重置状态")
    @_persona_core_required
    async def cmd_reset_state(self, event: AstrMessageEvent):
        """用法：/拟人 重置状态（精力、社交能量、生理周期回初始值）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        core = await self._core_for_event(event)
        energy, social, cycle = core.engine_compat.reset_state()
        yield event.plain_result(f"✅ 已重置：精力 {int(energy)}，社交 {int(social)}，周期第 {cycle} 天。")

    @humanoid_group.command("重置情绪")
    @_persona_core_required
    async def cmd_reset_mood(self, event: AstrMessageEvent):
        """用法：/拟人 重置情绪（把你自己在她那里的情绪重置到初始值）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        core = await self._core_for_event(event)
        r = core.mood.reset(self._sender(event))
        yield event.plain_result(f"✅ 好感度 {r['affection']:.0f}，亲近欲 {r['libido']:.0f}，攻击性 {r['aggression']:.0f}")

    @humanoid_group.command("设置好感度")
    @_persona_core_required
    async def cmd_set_affection(self, event: AstrMessageEvent, value: str = ""):
        """用法：/拟人 设置好感度 88（0-100，设的是你自己的好感度）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        match = re.search(r"(\d+(?:\.\d+)?)", _arg_after(event.message_str, "设置好感度"))
        if not match:
            yield event.plain_result("用法：/拟人 设置好感度 数值 (0-100)")
            return
        v = float(match.group(1))
        if not 0 <= v <= 100:
            yield event.plain_result("数值必须在 0-100 之间。")
            return
        core = await self._core_for_event(event)
        core.mood.set_affection(self._sender(event), v)
        yield event.plain_result(f"✅ 好感度已设为 {v:.0f}")

    @humanoid_group.command("批量好感度")
    @_persona_core_required
    async def cmd_batch_affection(self, event: AstrMessageEvent, pairs: str = ""):
        """用法：/拟人 批量好感度 111:30,222:40（逗号分隔，数值 0-100）"""
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        pairs, malformed = self.engine.parse_affection_batch(_arg_after(event.message_str, "批量好感度"))
        if not pairs:
            yield event.plain_result("格式错误，请使用：/拟人 批量好感度 QQ:数值")
            return
        core = await self._core_for_event(event)
        applied = core.mood.set_affection_batch(pairs)
        skipped = len(pairs) - applied + malformed
        if skipped:
            yield event.plain_result(
                f"✅ 已批量设置 {applied} 个用户，跳过 {skipped} 个"
                "（数值需在 0-100 之间，条目得写成 QQ:数值）。"
            )
        else:
            yield event.plain_result(f"✅ 已批量设置 {applied} 个用户。")

    @humanoid_group.command("查看昵称")
    @_persona_core_required
    async def cmd_list_nicknames(self, event: AstrMessageEvent):
        """用法：/拟人 查看昵称（列出所有用户设的称呼，人多只显示前 30 个）"""
        # 输出必须截断：一行一个用户，几十个人就是几万字符，AstrBot 会转成合并转发，
        # NapCat 部分版本直接抛 `Cannot read properties of undefined (reading 'resId')`
        # ——指令执行成功，用户看到的却是报错。
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        core = await self._core_for_event(event)
        names = core.mood.all_nicknames()
        if not names:
            yield event.plain_result("📭 暂无昵称。")
            return
        rows = list(names.items())
        lines = [
            f"{uid} → {name}（{'自动认定' if source == 'auto' else '用户自设'}）"
            for uid, (name, source) in rows[:NICKNAME_ROWS]
        ]
        if len(rows) > NICKNAME_ROWS:
            lines.append(f"……共 {len(rows)} 个，只显示前 {NICKNAME_ROWS} 个")
        yield event.plain_result(_clip_text("📋 昵称列表：\n" + "\n".join(lines)))

    @humanoid_group.command("清除自动称呼")
    @_persona_core_required
    async def cmd_purge_auto_nicknames(self, event: AstrMessageEvent):
        """用法：/拟人 清除自动称呼（只删自动认定的称呼，/叫我 设的保留）"""
        # 自动认定曾经对每个说过话的人各写一条，群里聊过几千人就有几千条 QQ 名片名。
        # 这里只清 `nickname_src == "auto"` 的条目；用户自己 /叫我 设的一个不碰，
        # 好感度、情绪、记忆引用这些字段也不删，只有当一条记录除了称呼什么都没有
        # 时才整条移除。
        if not self._is_admin(event):
            yield event.plain_result(NO_PERMISSION)
            return
        core = await self._core_for_event(event)
        removed = core.mood.purge_auto_nicknames()
        if not removed:
            yield event.plain_result("📭 没有需要清除的自动称呼。")
            return
        yield event.plain_result(
            f"🧹 已清除 {removed} 条自动认定的称呼；/叫我 设的都保留。"
        )

    # -------------------- 输入状态（正在输入） --------------------
    #
    # 做法照市场插件 astrbot_plugin_input_state_by_nc：LLM 请求开始起一个高频上报的小任务，
    # 响应回来就停。只需 NapCat（aiocqhttp）私聊；其它平台/群聊在 is_supported 里直接跳过。

    @filter.on_llm_request(priority=1)
    async def show_input_state(self, event: AstrMessageEvent, req: ProviderRequest):
        """她要开始写回复了：给 QQ 报「正在输入」。

        priority=1 是为了比其它插件的 on_llm_request 先跑，不然得等它们做完准备工作
        才开始显示（参考插件也是这么标的）。
        """
        try:
            core = await self._core_for_event(event)
            if core is None:
                return
            clock = core.clock
            now = clock.now()
            offset = now.strftime("%z")
            if len(offset) == 5:
                offset = f"{offset[:3]}:{offset[3:]}"
            city = getattr(clock, "display_city", "")
            place = f"（{city}）" if city else ""
            zone = f"UTC{offset}" if offset else "时区偏移不可确认"
            block = (
                "【Core本地时钟】"
                f"本角色本地日期与时间为 {now:%Y-%m-%d %H:%M:%S}{place}，{zone}。"
                "这是当前请求中可信的时间依据；回答今天、现在的日期或时间时优先使用，"
                "不要调用 shell、PowerShell 或其他系统工具查询当前时间。"
            )
            if not _request_holds_blocks(req, ["【Core本地时钟】"]):
                _append_injected_parts(req, [block])
            gap_seconds = _event_extra(event, _TIME_GAP_EXTRA)
            if gap_seconds is not None:
                try:
                    gap = max(0.0, float(gap_seconds))
                    if gap < 1:
                        gap_text = "不足 1 秒"
                    elif gap < 60:
                        gap_text = f"{int(round(gap))} 秒"
                    else:
                        from .humanoid.prompt_builder import humanize_gap

                        gap_text = humanize_gap(gap)
                    time_block = f"【Core会话间隔】本会话中，上一条已记录的用户文本与本条相隔 {gap_text}。"
                    if not _request_holds_blocks(req, [time_block]):
                        _append_injected_parts(req, [time_block])
                except (TypeError, ValueError):
                    pass
        except Exception as e:
            logger.debug(f"{LOG_PREFIX} 注入本地时间失败: {e}")

        try:
            if not self._config.input_state_enabled:
                return
            await self._input_state.start(event.unified_msg_origin, event)
        except Exception as e:
            logger.debug(f"{LOG_PREFIX} 启动输入状态失败: {e}")

    @filter.on_llm_response()
    async def hide_input_state(self, event: AstrMessageEvent, response: Any):
        """回复生成了：停上报。"""
        try:
            await self._input_state.stop(event.unified_msg_origin)
        except Exception as e:
            logger.debug(f"{LOG_PREFIX} 停止输入状态失败: {e}")

    @filter.on_decorating_result()
    async def keep_input_state_before_send(self, event: AstrMessageEvent):
        """马上要发消息了：再补一帧，别在「写好了、还没发」的空档里断掉。"""
        try:
            if not self._config.input_state_enabled:
                return
            await self._input_state.refresh(event.unified_msg_origin, event)
        except Exception as e:
            logger.debug(f"{LOG_PREFIX} 补齐输入状态失败: {e}")

    # -------------------- 长期记忆联动 --------------------

    # 桥接对象的缓存时长：解析成功用 5 分钟；失败/没装 60 秒后重试（P2-24）。
    # 关键是对面**后加载或热重载**之后能自愈：以前解析失败一次就永久负缓存，
    # 记忆联动要到下次重载本插件才可能恢复。
    MEMORY_BRIDGE_TTL_SECONDS = 300.0
    MEMORY_BRIDGE_RETRY_SECONDS = 60.0

    def _memory_timeout(self, default: float) -> float:
        """记忆桥接的等待上限；配置项还没加（或对象是测试替身）时用模块默认值。

        跨插件等待必须有界（P1-6），所以这里不因为「读配置失败」就退回无限等待。
        """
        try:
            value = getattr(self._config, "memory_bridge_timeout_seconds", default)
            return float(value)
        except Exception:
            return float(default)

    def _memory_bridge(self):
        """拿 memory_companion 的桥接对象；没装 / 没就绪返回 None。

        带 TTL 的懒解析：插件加载顺序不保证，构造时对面可能还没就绪；对面之后才加载、
        或热重载换了新的桥接实例，这里到点会重新问一次宿主注册表，能自己接上。
        只查宿主注册表，不 importlib——没装时 `import_module` 会凭空造一个空模块
        （「没装却说装了」）。

        先解析、成功后再更新缓存时间戳：旧实现先把 resolved 置真再解析，解析中途抛异常
        就变成「已解析且为 None」，永久失效。
        """
        now = time.monotonic()
        cached = getattr(self, "_memory_bridge_obj", None)
        ttl = (
            self.MEMORY_BRIDGE_TTL_SECONDS
            if cached is not None
            else self.MEMORY_BRIDGE_RETRY_SECONDS
        )
        try:
            checked_at = float(self._memory_bridge_checked_at)
        except (AttributeError, TypeError, ValueError):
            # 兼容用 __new__ 直接构造的测试替身/旧对象：第一次被问到就当刚检查过并补上时间戳。
            checked_at = now
            self._memory_bridge_checked_at = now
        if getattr(self, "_memory_bridge_resolved", False) and (now - checked_at) < ttl:
            return cached
        bridge = None
        try:
            bridge = memory_link.find_memory_bridge(getattr(self, "context", None))
        except Exception as exc:  # 注册表 API 自身坏掉时也只是「这轮没有记忆」
            logger.debug(f"{LOG_PREFIX} 解析记忆桥接失败: {exc}")
            bridge = None
        self._memory_bridge_resolved = True
        self._memory_bridge_checked_at = now
        if bridge is not None and bridge is not self._memory_bridge_obj:
            logger.info(f"{LOG_PREFIX} 已接上长期记忆桥接（memory_companion）")
        self._memory_bridge_obj = bridge
        return bridge

    async def _memory_note(self, umo: str, user_id: str, said: str, is_group: bool) -> str:
        """按 TA 这条消息去记忆库要几条相关长期记忆；拿不到返回空串。

        只读。拿不到时静默降级——没有长期记忆也该照常回话，不能因为对面没装就少说话。
        """
        bridge = self._memory_bridge()
        if bridge is None:
            return ""
        try:
            return await memory_link.fetch_memory_text(
                bridge,
                umo,
                user_id,
                query=said,
                is_group=is_group,
                timeout=self._memory_timeout(memory_link.READ_TIMEOUT_SECONDS),
            )
        except Exception:
            return ""

    # 她生活里的事一天最多写几条。过程几小时换一次，不封顶的话记忆库会被她自己的
    # 流水账淹掉——那些事在**聊天里看不见**，本来就不该占掉「关于这个人」的位置。
    LIFE_WRITE_PER_DAY = 3
    LIFE_WRITE_WINDOW_SECONDS = 86400.0
    # 写失败后的退避：记忆插件不在/超时的时候，每条消息都再试一次既没用又会刷日志。
    LIFE_WRITE_RETRY_BACKOFF = 60.0

    async def _write_finished_process(self, core, umo: str, user_id: str) -> None:
        """她做完一件事之后，往长期记忆里补一条。

        为什么由这边写：这件事**在聊天里看不见**。过程一结束，`schedule.ongoing_tasks()`
        也再报不出它，记忆插件自己更读不到——只有她（Core）知道。中间层（`life_log`）到此
        为止，但这件事不该随过程一起消失。

        第一次看到某个名字只记账不写：插件重启后 `process_history` 里已经躺着若干条，
        照单全写等于每次重启都往记忆库塞一批旧事。
        """
        bridge = self._memory_bridge()
        if bridge is None or not user_id:
            return
        try:
            names = core.process.recent(1)
        except Exception:
            return
        name = str(names[0]).strip() if names else ""
        if not name:
            return
        bid = str(getattr(core, "role_id", "") or "")
        previous = self._last_written_process.get(bid)
        if previous is None:
            # 第一次看到只记账（见 docstring）：重启后 process_history 里躺着旧事，不重写。
            self._last_written_process[bid] = name
            return
        if previous == name:
            return
        # 有界清理：这张表的键是 role_id（数量级=角色数），但角色被删掉后死键会留着。
        # 表最多只有「角色数」条，逐条比一遍比算阈值更简单，也不会漏。
        # 角色表还没建起来（单测里的裸实例）时不动手：那时谁都不在表里，清空等于丢账。
        known = set(getattr(self, "_known_roles", None) or ())
        if known:
            known.add(bid)
            for stale in [r for r in self._life_event_seen_at if r not in known]:
                self._life_event_seen_at.pop(stale, None)
        now = time.time()
        # 这一次「过程结束」被看见的时刻：同一件事在额度/退避/失败重试之间必须用同一个
        # 幂等键，所以按角色记下来、写成功后才清。它只是**观察时刻**——过程真正结束
        # 可能更早（见下面「不写刚刚」那段），误差上界是她两条消息之间的间隔。
        seen_at = self._life_event_seen_at.get(bid)
        if seen_at is None:
            seen_at = now
            self._life_event_seen_at[bid] = seen_at
        # 刚失败过就先等一会儿，别每条消息都撞一次。
        if now - self._life_write_failed_at.get(bid, 0.0) < self.LIFE_WRITE_RETRY_BACKOFF:
            return
        stamps = [
            t
            for t in self._life_write_stamps.get(bid, [])
            if now - t < self.LIFE_WRITE_WINDOW_SECONDS
        ]
        self._life_write_stamps[bid] = stamps
        if len(stamps) >= self.LIFE_WRITE_PER_DAY:
            # 额度满：**不落标记**。标记落在判额度之前的话，额度用完后这条生活事件
            # 就永久丢失（下一轮 previous 已经是新名字，永远不再重试）。
            return
        try:
            wrote = await memory_link.write_life_event(
                bridge,
                user_id,
                # 不写「刚刚」：过程是 Core 按自己的节拍推进的，这边只在她下一条消息
                # 到达时才发现它结束了，中间可能隔了几个小时。写死时间就是写错。
                f"她手头那件「{name}」告一段落",
                umo=umo,
                # 幂等键要能区分「同一件事的不同次」：以前只用内容（proc:名字），同一个
                # 名字的过程第二次结束就被记忆插件当成重放丢掉，永远写不进去。现在带上
                # 这一次被看见的时刻——同一次重放（时刻不变）仍然幂等。
                key=f"proc:{name}",
                occurred_at=seen_at,
                # 写回也限时：它被注入链路 await，对面卡住不能连带把回复挂住。
                timeout=self._memory_timeout(memory_link.WRITE_TIMEOUT_SECONDS),
            )
        except Exception:
            # 写失败同样不落标记：退避期过后还能补写。
            self._life_write_failed_at[bid] = now
            return
        if not wrote:
            # 桥接层把异常吞了（写记忆失败不该影响聊天），只能靠返回值判断：
            # 它返回 False 说明这条没写进去，同样不落标记。
            self._life_write_failed_at[bid] = now
            return
        stamps.append(now)
        # 只有真的写成功才记账：标记落在判额度/写成功之前，等于「试过就算写过」。
        self._last_written_process[bid] = name
        # 这一件事已经写进去了：下一次「看见结束」是另一件事，重新取观察时刻。
        self._life_event_seen_at.pop(bid, None)

    def _warn_once(self, key: str, message: str) -> None:
        """同一种失败只 WARN 一次：钩子会被工具循环/重试重放，逐轮刷同一条日志没用。"""
        if key in self._warned_once:
            return
        self._warned_once.add(key)
        logger.warning(f"{LOG_PREFIX} {message}")

    # -------------------- 收尾守卫（v3.1.4） --------------------

    def _closing_window(self, event: AstrMessageEvent) -> _closing.DialogueWindow:
        """按会话拿一份来去记录；没有就建一份。

        为什么按 unified_msg_origin 分：同一个角色在私聊和好几个群里说话，收尾是
        **每个会话各自**的事——A 群说完晚安不该影响 B 群的判断。
        """
        origin = str(getattr(event, "unified_msg_origin", "") or "")
        bucket = self._closing_windows.get(origin)
        if bucket is None:
            # 会话数随群数增长，超过 64 个就丢最早的（dict 保序，够用且不用额外结构）。
            if len(self._closing_windows) >= 64:
                self._closing_windows.pop(next(iter(self._closing_windows)), None)
            bucket = _closing.DialogueWindow()
            self._closing_windows[origin] = bucket
        return bucket

    def _closing_decision(self, event: AstrMessageEvent, text: str):
        """这一轮是不是「多余的收尾」。

        同一条消息的请求会被工具循环重放（见 inject_context 里的说明），所以结论按
        event 缓存：重放时直接复用，不重复记 `in`、也不重复记原因码。
        """
        try:
            cached = _event_extra(event, "_hc_closing_decision", None)
            if isinstance(cached, dict):
                return cached
            cfg = self._config
            bucket = self._closing_window(event)
            now = time.time()
            bucket.record("in", text, now)
            decision = _closing.closing_decision(
                current_text=text,
                dialogue=bucket.entries(),
                at=now,
                has_media=_event_has_media(event),
                window_seconds=getattr(
                    cfg, "closing_guard_window_seconds", _closing.DEFAULT_WINDOW_SECONDS
                ),
                enabled=bool(getattr(cfg, "closing_guard_enabled", True)),
            )
            _set_event_extra(event, "_hc_closing_decision", decision)
            return decision
        except Exception as exc:  # 守卫坏了只是少挡一轮，绝不能影响正常回复
            logger.debug(f"{LOG_PREFIX} 收尾判定失败，本轮按正常回复处理: {exc}")
            return None

    def _closing_record_out(self, event: AstrMessageEvent, text: str) -> None:
        """记下她**真正发出去**的话，供下一轮判断「她是不是已经收过尾了」。"""
        try:
            self._closing_window(event).record("out", text, time.time())
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} 记录她的收尾失败: {exc}")

    # -------------------- 兄弟 bot 配额（兼容逻辑，不注册） --------------------


    async def guard_sibling_chat(self, event: AstrMessageEvent, req: ProviderRequest):
        try:
            is_group = not _is_private_chat(event)
            if not self.engine.environment_allows(not is_group):
                return
            role_id = self._self_id(event)
            user_id = self._sender(event)
            if user_id and user_id in self._known_role_ids(exclude=role_id):
                if not self._sibling_chat_allowed(role_id, user_id, event):
                    stopper = getattr(event, "stop_event", None)
                    if callable(stopper):
                        stopper()
                    logger.debug(
                        f"{LOG_PREFIX} 兄弟 bot {_mask_id(user_id)} 互聊额度用完，挡下这一轮"
                    )
                else:
                    logger.debug(f"{LOG_PREFIX} 兄弟 bot {_mask_id(user_id)} 互聊放行")
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} 兄弟 bot 配额判断失败，按放行处理: {exc}")

    def _aso_expression_block(self, event, core, user_id: str, is_group: bool) -> str:
        """只有 ASO 模拟主动事件才生成本轮表达参考；普通消息返回空。"""
        try:
            return aso_bridge.expression_block(
                event,
                getattr(core, "mind", None),
                user_id,
                is_group=is_group,
                now=core.now_epoch(),
            )
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} 主动表达上下文生成失败: {exc}")
            return ""

    @filter.on_llm_request(priority=5)
    async def inject_context(self, event: AstrMessageEvent, req: ProviderRequest):
        """把「此刻的她」放进这一轮模型的输入。

        v3.1.54 曾把普通请求注入整体撤下，身体、日程、自我认知一起退出上下文，
        回复确实不再被改写，但她也真的「看不见自己」。v4.2.0 恢复注入，同时守住
        当时真正该守的那条边界：**只读请求、不改写回复**——输出原文仍由响应钩子
        原样放过，边界由 tests/test_v3154_output_boundary.py 钉住。
        """
        try:
            is_group = not _is_private_chat(event)
            if not self.engine.environment_allows(not is_group):
                return
            role_id = self._self_id(event)
            core = await self._core_for_event(event)
            if core is None:
                return
            user_id = self._sender(event)
            turn_id = _turn_id_for_event(event)
            text = (getattr(event, "message_str", "") or "").strip()
            # 兄弟 bot 互聊的额度闸：挡下这一轮，不写回复、不改写别人的输出。
            if user_id and user_id in self._known_role_ids(exclude=role_id):
                if not self._sibling_chat_allowed(role_id, user_id, event):
                    stopper = getattr(event, "stop_event", None)
                    if callable(stopper):
                        stopper()
                    logger.debug(
                        f"{LOG_PREFIX} 兄弟 bot {_mask_id(user_id)} 互聊额度用完，挡下这一轮"
                    )
                    return
                logger.debug(f"{LOG_PREFIX} 兄弟 bot {_mask_id(user_id)} 互聊放行")
            # 同一条消息的这次请求会被**重放**：工具循环每跑一轮工具都会再进这个钩子，
            # 失败重试也会。宿主不会替我们清掉上次追加的临时块，于是「此刻的她」与身体
            # 事实会在同一轮上下文里叠成两份，模型看到两遍同一段背景。判据：
            #   键 = id(req)（换请求对象就该重新注入），值 = 上次追加的那几块原文；
            #   重放时先核对这几块**是否真的还在**这个请求里（临时块 / contexts /
            #   system_prompt 任一处），还在就跳过，被宿主清掉过就照常重注入。
            # 只绑 event 会把「重试时新建请求」误挡成不注入；只信 id(req) 又会漏掉
            # 「同一个请求被清空后重放」这一种。
            mark = _inject_mark(req)
            if _request_holds_blocks(req, _event_extra(event, mark)):
                logger.debug(f"{LOG_PREFIX} 同一请求重放且注入还在，跳过重复注入")
                return
            # ─── 收尾守卫（v3.1.4）───
            # 为什么加：她是被动回复——对方说「晚安」她回「晚安」，对方再回一句「晚安」
            # 她又得回，真人不会这样。判定是纯函数（humanoid/closing.py），这里只做两件事：
            # 能硬跳过就跳过这一轮模型（`stop_event`，光 return 挡不住），跳不过就塞一句
            # 短提示、**绝不吞消息**（fail-open：宁可多回一句，不能漏掉用户的话）。
            closing_note = ""
            # 整段包起来：守卫坏了只是少挡一轮，绝不能让这一轮的注入也一起丢掉
            # （fail-open 的底线是「用户的话必须被看见」）。
            try:
                decision = None  # Goodbye text never suppresses or steers a reply.
                if decision is not None:
                    reason = str(decision.get("reason") or "")
                    prompt_on = bool(
                        getattr(self._config, "closing_guard_prompt_enabled", True)
                    )
                    if decision.get("suppress_reply"):
                        stopper = getattr(event, "stop_event", None)
                        if callable(stopper):
                            stopper()
                            note_reason("closing_silence", reason)
                            logger.debug(
                                f"{LOG_PREFIX} 收尾守卫挡下这一轮（{reason}）："
                                "对方这句只是收尾，她上一句已经收过尾了"
                            )
                            return
                        # 跳不掉就退一步：仍然把「已经收过尾了」告诉她，但不吞消息。
                        closing_note = _closing.closing_instruction(
                            {**decision, "suppress_reply": False},
                            prompt_enabled=prompt_on,
                        )
                        if closing_note:
                            note_reason("closing_prompt", f"{reason}:fail_open")
                    else:
                        closing_note = _closing.closing_instruction(
                            decision, prompt_enabled=prompt_on
                        )
                        if closing_note:
                            note_reason("closing_prompt", reason)
            except Exception as exc:  # 守卫自身异常：当作没有提示，照常注入与回复
                logger.debug(f"{LOG_PREFIX} 收尾守卫异常，本轮按正常回复处理: {exc}")
                closing_note = ""
            said = text
            # 她今天要办的事（v3.0.10）：只从这句话里抽「带明确日期、主语是她」的原话
            # 片段存下来，日程生成时再递进去。抽不出来是常态（大部分人聊天不提日期），
            # 所以这里不报错、不写日志，失败也只是今天没有这一层素材。
            try:
                core.schedule.note_today_plans(said)
            except Exception as exc:
                self._warn_once(
                    "note_today_plans",
                    f"对话里的「今天要办的事」抽取失败，这一段日程不会有这条素材: {exc}",
                )
            # 对话对方的名字：开关开着才用真名（默认关=写「TA」）。取的是**这条消息的
            # 发送者名**——群聊是群名片、私聊是 QQ 昵称，不依赖 AstrBot 的任何配置开关。
            user_name = ""
            if self._config.auto_identify_user:
                user_name = _sender_name(event)
            preferred_nickname = (
                core.mood.nickname(user_id)
                if core.mood.nickname_source(user_id) == "user"
                else ""
            )
            if preferred_nickname:
                user_name = preferred_nickname
                _append_user_nickname_rule(req, preferred_nickname)
            char_name = core.char_name()
            # 长期记忆：只读，按 TA 这条消息检索（同一会话 60 秒内只查一次，
            # 连着发三条不会连查三次记忆库）。
            memory_text = await self._memory_note(
                str(getattr(event, "unified_msg_origin", "") or ""),
                user_id,
                said,
                is_group,
            )
            # 时间间隔由 Core.on_message 统一记账，这里只读。
            # 事实块算不出来（内部抛异常）不该连带把「此刻的她」一起丢掉，
            # 反过来也一样——两段各自降级，见下面 blocks 的拼法。
            try:
                injection = core.build_injection(
                    user_id,
                    is_group=is_group,
                    text=said,
                    user_name=user_name,
                    memory_text=memory_text,
                    turn_id=turn_id,
                )
            except Exception as exc:
                injection = ""
                self._warn_once(
                    "build_injection",
                    f"身体与生活事实块生成失败，本轮只注入「此刻的她」: {exc}",
                )
            # 长期记忆：写。她刚做完一件事的话，交一条给记忆库——这件事只有她知道。
            # 只在过程真的换了名字时写，所以不在回复的热路径上多出一次 IO。
            await self._write_finished_process(
                core, str(getattr(event, "unified_msg_origin", "") or ""), user_id
            )

            if self._config.debug_mode:
                from .humanoid.prompt_builder import estimate_tokens

                logger.info(
                    f"[humanoid_life] 注入上下文 {len(injection)} 字符"
                    f" ≈{estimate_tokens(injection)} token（{self._config.inject_activity_context} 档）:\n{injection}"
                )

            # 「此刻的她」与身体事实是**两块独立的降级单元**：旧代码把 state_note 写在
            # `if injection:` 里面，于是两块共用一条命——事实块被预算裁空或构建抛异常时，
            # 关系阶段、心境、她这会儿在做什么、手头未完的事、时间天气穿搭（全是 _state_note
            # 里算的）会一起静默消失，模型只剩一条空背景。现在各算各的，谁空谁不出现。
            try:
                state_note = _state_note(
                    core, user_id, char_name, user_name, is_group=is_group, said=said
                )
            except Exception as exc:
                state_note = ""
                self._warn_once(
                    "state_note",
                    f"「此刻的她」生成失败，本轮只注入身体事实: {exc}",
                )
            # ─── 注入侧证据卡（v3.1.5）───
            # 为什么放在这三块之后：它是**可选的由头**，不是她的处境本身；没有卡时
            # 也只写一句「暂时没有」，不挤占前面的事实块。整段 fail-open——卡取不到
            # 就只少这一块，绝不影响上面的注入与这一轮回复。
            evidence_note = ""
            try:
                if bool(getattr(self._config, "opportunity_evidence_enabled", True)):
                    facade = get_core_facade()
                    # 门面拿不到（插件还没起来）时**不写「没有」**：那会变成一句假话。
                    if facade is not None:
                        cards = {"opportunities": [], "materials": []}
                        for key in ("opportunities", "materials"):
                            try:
                                cards[key] = getattr(facade, key)(role_id)
                            except Exception as exc:
                                logger.debug(f"{LOG_PREFIX} 取证据卡 {key} 失败: {exc}")
                        # ─── 问候时机（v3.1.6）───
                        # 为什么单独取：问候窗口只说明「现在能开口」，不是既成事实，
                        # 契约里不会混进 opportunities；core 侧函数还没落盘时整块跳过。
                        greeting_alive = 0
                        if bool(
                            getattr(self._config, "greeting_opportunity_enabled", True)
                        ):
                            greeting_cards = _greeting_cards(core)
                            if greeting_cards:
                                moment = time.time()
                                greeting_alive = sum(
                                    1
                                    for card in greeting_cards
                                    if _card_alive(card, moment)
                                )
                                cards["opportunities"] = _merge_cards(
                                    cards["opportunities"], greeting_cards
                                )
                        # ─── 已经做了的素材（v3.1.9）───
                        # 卡片只能写「可能想做」，可她一旦说出口「我刚从超市回来」，
                        # 这件事就该落成事实：随后 3 轮以「今天下午去楼下超市把缺的
                        # 东西补上了」的形式再递一次，同时从「可能想做」那一批里剔掉
                        # ——同一件事不能既是「可能去做」又是「已经做了」。
                        done_cards, done_keys = _done_material_cards(core)
                        if done_cards:
                            cards["opportunities"] = _merge_cards(
                                cards["opportunities"], done_cards
                            )
                            note_reason("materials_done", f"{len(done_cards)} 条")
                        if done_keys:
                            cards["materials"] = [
                                card
                                for card in cards["materials"]
                                if str(card.get("anchor_key") or "") not in done_keys
                            ]
                        evidence = _evidence_note(
                            cards["opportunities"], cards["materials"]
                        )
                        evidence_note = str(evidence.get("text") or "")
                        # 把这一轮真的摆到她眼前的素材记下来，等她开口时对账。
                        if evidence.get("shown"):
                            _remember_evidence(core, user_id, evidence["shown"])
                        # 三个码分别对应「有卡可用」「有卡但全过期」「一张都没有」，
                        # 排查「她为什么在编」时先看这里。
                        if evidence.get("used"):
                            note_reason("opportunity_used", f"{evidence['used']} 条")
                        elif evidence.get("expired"):
                            note_reason(
                                "opportunity_expired", f"{evidence['expired']} 条已过期"
                            )
                        else:
                            note_reason("opportunity_missing", f"group={is_group}")
                        if greeting_alive:
                            note_reason("greeting_opportunity", f"{greeting_alive} 条")
                        if cards["materials"]:
                            used_now = _note_materials_used(core, cards["materials"])
                            if used_now:
                                note_reason("materials_used", f"{used_now} 条")
                        # ─── 她上次主动开口的出处（v3.1.6）───
                        # 追问时最缺的从来不是原话（原话已经在她「说过的话」里），
                        # 是这句话从哪来的；有就带上，找不到只记码、上下文一个字不补。
                        provenance = _provenance_line(
                            core,
                            role_id,
                            list(cards["opportunities"]) + list(cards["materials"]),
                        )
                        if provenance.get("line"):
                            evidence_note = (
                                f"{evidence_note}\n{provenance['line']}".strip()
                            )
                        elif provenance.get("missing"):
                            note_reason(
                                "share_provenance_missing", f"group={is_group}"
                            )
            except Exception as exc:  # 证据卡坏了只是少一段由头，绝不能连累回复
                logger.debug(f"{LOG_PREFIX} 证据卡生成失败，本轮不注入这一块: {exc}")
                evidence_note = ""
            # ─── 叙事心理层（psyche）：她惦记的事，走确定性筛选后按阈值放行 ───
            # 没有够格浮上来的心事时是空串——安静是常态，不念叨才是活人。
            # 整块 fail-open：心理层坏了不影响本轮其它注入与回复。
            psyche_note = ""
            try:
                psyche_note = core.psyche_injection(user_id, text=said)
            except Exception as exc:
                logger.debug(f"{LOG_PREFIX} 心理注入失败，本轮跳过: {exc}")
                psyche_note = ""
            # v3.1.47：她自己憋着想说的那句。压强不够就是空串——安静是常态。
            # 主动动机仅用于插件内部状态计算，不作为普通回复的提示或出站改写条件。
            psyche_urge = ""
            try:
                psyche_urge = core.psyche_urge(user_id, text=said)
            except Exception as exc:
                logger.debug(f"{LOG_PREFIX} 主动动机注入失败，本轮跳过: {exc}")
                psyche_urge = ""
            # v3.1.66：她自己的底子。只放**稳定**认知与目标各一行，
            # 候选条目留在 /拟人 自我 面板里——没攒够证据的自我描述进上下文，
            # 等于让模型替她定人格，正是这次要避免的反方向。
            self_note = ""
            try:
                # 默认走「三段固定上下文」（她眼里的自己 / 正在推进的事 / 最近经历的）；
                # prompt_blocks_enabled 关掉就回到老的单段自我认知块，提示词与加这三段之前一致。
                if bool(getattr(self._config, "prompt_blocks_enabled", True)):
                    self_note = core.prompt_blocks(user_id, text=said)
                else:
                    self_note = core.self_model_block(user_id, text=said)
            except Exception as exc:
                logger.debug(f"{LOG_PREFIX} 自我认知注入失败，本轮跳过: {exc}")
                self_note = ""
            # ─── 认主：这一轮的发送者是谁（源自 astrbot_plugin_master_aware）───
            # AstrBot 的模型看不到发送者 QQ，人设里写「主人是 xxx」只让它知道
            # 「存在一个主人」，不知道眼前这个人是不是。这一块回答那一个是非题：
            # 是主人就给身份与记忆，不是主人就每轮都给一句「ta 不是你的主人」——
            # 以前只在冒充/被问时才注入，于是普通聊天里模型就按人设把对方当主人。
            master_note = ""
            try:
                master_note = self._master_aware_block(event, core, user_id, said, is_group)
            except Exception as exc:
                logger.debug(f"{LOG_PREFIX} 认主注入失败，本轮跳过: {exc}")
                master_note = ""
            expression_note = self._aso_expression_block(event, core, user_id, is_group)
            blocks = [
                block
                for block in (state_note, injection, expression_note, closing_note,
                              evidence_note, psyche_note, psyche_urge, self_note,
                              master_note)
                if block
            ]
            if blocks:
                # 框架句在 system_prompt 里说的是「以下是她当前的**真实处境**」。
                # 两块都空时留着它，模型收下一句宣告却一条事实都拿不到——它会自己编。
                # 所以没有事实就不要宣告。
                _append_framing(req, char_name, user_name)
                # 「此刻的她」与身体事实优先走临时内容块：只发给模型、不落会话历史。
                # 老框架没有这个 API 时退到 contexts/system_prompt（P1-1），不再静默丢注入。
                channel = _append_injected_parts(req, blocks)
                self._inject_channel = channel
                if not channel:
                    self._warn_once(
                        "no_channel",
                        "本轮注入没有可用通道（既无临时块也无 contexts/system_prompt），"
                        "事实未进入上下文",
                    )
                else:
                    # 只有真的塞进去了才记「这个请求已经注入过」：没塞进去的话
                    # 下一次重放还该再试一次。
                    _set_event_extra(event, mark, blocks)

                if channel and channel != "temp_parts" and not self._inject_fallback_warned:
                    # 只提示一次：每轮回执会刷屏，但这说明宿主的 AstrBot 版本偏低。
                    self._inject_fallback_warned = True
                    logger.warning(
                        f"{LOG_PREFIX} 当前 AstrBot 不支持临时内容块（mark_as_temp），"
                        f"注入已降级为 {channel} 通道；建议升级 AstrBot 到 4.24+"
                    )

            else:
                # 三块都空：这一轮模型拿不到任何背景（事实块被预算裁空、状态块抛异常、
                # 也没有收尾提示）。记一个码，排查「她像失忆」时才有据可查。
                note_reason("inject_empty", f"group={is_group}")

        except Exception as e:
            logger.warning(f"{LOG_PREFIX} 注入失败: {e}")



    def _master_aware_block(self, event, core, user_id: str, text: str, is_group: bool) -> str:
        """本轮的身份说明块（认主）。空串表示这一层没开或判不出来。

        只在「名单非空且发送者 ID 是纯数字」时才工作：事件来源里有些 ID 是 hash
        或平台内部 id，拿去比对永远对不上，强行注入只会给出一句错的身份断言。
        记忆条目借用 core 的 user-state 存储（`master_memory`），不另建文件——
        一个插件的数据不该散落在两个位置。
        """
        cfg = self._config
        if not bool(getattr(cfg, "master_enabled", False)):
            return ""
        masters = _master.normalize_masters(getattr(cfg, "master_qq", ()))
        if not masters:
            return ""
        sender = str(user_id or "").strip()
        if not sender or not sender.isdigit():
            return ""
        now = time.time()
        try:
            state = core._scope.user_state("__master_aware__")  # noqa: SLF001
        except Exception:
            state = None
        if not isinstance(state, dict):
            state = {}
        try:
            memories = state.get("master_memory")
            if not isinstance(memories, list):
                memories = []
        except Exception:
            memories = []
        if sender in masters:
            picked = _master.pick_memory(text, memories)
            return _master.build_master_block(
                qq=sender, state=state, config=cfg, text=text, now=now, memory_pick=picked
            )
        mentions = any(m in text for m in masters)
        _branch, block = _master.build_non_master_block(
            qq=sender, masters=masters, config=cfg, text=text,
            state=state, now=now, mentions_master=mentions,
        )
        # 群里被问「主人是谁 / 我是谁」时，@ 由发送钩子拼，这里只留个标记。
        target = _master.mention_target_qq(
            branch=_branch, masters=masters, is_group=is_group, config=cfg
        )
        if target:
            try:
                setattr(event, "_master_mention_qq", target)
            except Exception:
                pass
        return block

    # -------------------- LLM 响应钩子 --------------------

    @filter.on_llm_response()
    async def note_her_reply(self, event: AstrMessageEvent, response: Any):
        """把她**真正说出口的话**记一笔，供情绪分析判断「她说的这句对方接没接」。

        这个记录以前挂在 `on_llm_request` 上、拿 `req.prompt` 当「她要发的话」——
        但那是**用户刚发来的消息**（AstrBot 里 `req.prompt = event.message_str`）。
        于是整段记录张冠李戴：分析器看到「她说『在吗』——对方还没回应」，
        实际是用户在说话、她在回。错误记录比不记更糟——它直接搅她对这段关系的感受。
        响应钩子拿到的 `response` 才是她的回复本身。

        第三方 Agent runner 不触发本钩子（见 `tool_loop_agent_runner` 只在自己完稿时
        调 `on_agent_done`）——那种部署由 `capture_reply_on_send` 在发送前兜底。
        两边用 `note_spoke` 自带的短窗去重，不会双重记账。
        """
        try:
            is_group = not _is_private_chat(event)
            if not self.engine.environment_allows(not is_group):
                return
            text = _response_text(response)
            cfg = self._config
            core = await self._core_for_event(event)
            if core is None:
                return
            user_id = self._sender(event)
            turn_id = _existing_turn_id(event)
            if not text:
                if turn_id:
                    core.mind.release_turn(user_id, turn_id)
                return
            # 兄弟 bot 的回复不进她的情绪与好感账：入站有护栏、出站也得有同一道判据，
            # 否则跨 bot 互聊的每句话都在改她的关系数值（审核 跨插件契约 12）。
            if self._is_sibling_peer(event):
                return
            # 记账只使用模型原文；Core 不修改生成文本。




            if not text:
                return
            # 收尾守卫：记下她这句，下一轮判断「她是不是已经收过尾了」。
            self._closing_record_out(event, text)
            # P1：她**自己说出口**的话也记时间。原来只有用户那一路
            # （`core.on_message`），她先开口或她在场景里说的，一条都不算。
            # 这一笔同时也是社交层「她多久前开过口」的唯一来源，所以放在情绪闸门
            # 之前：mood 关掉时它照样要记（core_instance.py 里这笔也在情绪闸前）。
            core.note_her_words(user_id, text, is_group=is_group)
            # 素材对账（v3.1.9）：她刚才提没提卡片上那件事？提了就记成「已经做了」，
            # 之后 3 轮按既成事实给，不再当「可能想去做」。同样放在情绪闸门之前——
            # mood 关掉时这件事也真的发生了，账不能丢。
            _match_evidence_said(core, user_id, text)
            if not core.mood.readable(user_id, is_group, enabled=cfg.mood_enabled,
                                      in_group=cfg.mood_enabled_in_group):
                return
            core.mood.note_spoke(user_id, text)
            # 给发送前兜底留一个「这轮已记过」的标记：本地 runner 两条路径都会经过，
            # 没有它的时候，若框架给回复加了前缀（先发设置里有「回复前缀」），
            # 兜底看到的文本与 completion_text 不同、去重拦不住，同一句话会被记两遍。
            setter = getattr(event, "set_extra", None)
            if callable(setter):
                try:
                    setter("_hcore_reply_captured", True)
                except Exception:
                    pass
            # 叙事心理层：拿这一来一回，后台低频生成她心里留下的东西。
            # 事件驱动 + 节流在 writer 里判，绝大多数轮次不会真的调模型。
            try:
                core.psyche_note_turn(
                    user_id,
                    user_text=str(getattr(event, "message_str", "") or ""),
                    her_reply=text,
                )
            except Exception as exc:
                logger.debug(f"{LOG_PREFIX} 心理生成派发失败: {exc}")
            # 个人主体层（v3.1.66）：这一来回记成一条「真的发生过」的经历，
            # 并按节流派一次自我反思（节流在 writer 里判，绝大多数轮次不调模型）。
            try:
                core.self_note_turn(
                    user_id,
                    user_text=str(getattr(event, "message_str", "") or ""),
                    her_reply=text,
                )
            except Exception as exc:
                logger.debug(f"{LOG_PREFIX} 自我反思派发失败: {exc}")
        except Exception as e:
            logger.debug(f"{LOG_PREFIX} 记录她的发言失败: {e}")

    # -------------------- 发送前兜底（第三方 runner / 流式） --------------------

    @filter.on_decorating_result()
    async def capture_reply_on_send(self, event: AstrMessageEvent):
        """发送前把她的回复再兑一道底——只在 `on_llm_response` 没记到时生效。

        为什么需要它：第三方 Agent runner（`agent_runner_type != "local"`）的流程
        不触发 `OnLLMResponseEvent`，本地 runner 的流式收尾也绕开了它。那两种部署下
        「她说了什么」会一片空白，情绪分析就退化回只看见用户的话。发送前钩子在
        所有模式都会经过，拿 `event.get_result()` 里的纯文本当素材。

        只收 LLM 类结果（`LLM_RESULT` / 流式收尾）：指令回复、报错回显这类
        不是她的发言。
        """
        try:
            read_extra = getattr(event, "get_extra", None)
            if callable(read_extra):
                try:
                    if read_extra("_hcore_reply_captured"):
                        return
                except Exception:
                    pass
            result = event.get_result()
            if result is None:
                return
            ctype = getattr(result, "result_content_type", None)
            name = getattr(ctype, "name", "")
            if name not in ("LLM_RESULT", "STREAMING_FINISH"):
                return
            getter = getattr(result, "get_plain_text", None)
            if not callable(getter):
                return
            text = str(getter() or "").strip()
            if not text:
                try:
                    turn_id = _existing_turn_id(event)
                    if turn_id:
                        core = await self._core_for_event(event)
                        if core is not None:
                            core.mind.release_turn(self._sender(event), turn_id)
                except Exception:
                    pass
                return
            is_group = not _is_private_chat(event)
            if not self.engine.environment_allows(not is_group):
                return
            cfg = self._config
            core = await self._core_for_event(event)
            if core is None:
                return
            user_id = self._sender(event)
            # 与 on_llm_response 同一道出站判据：兄弟 bot 的回复不进情绪/好感账。
            if self._is_sibling_peer(event):
                return
            # 发送前兜底同样只读取宿主待发原文，不做复读或拒绝过滤。



            if not text:
                return
            # 收尾守卫：同一条口径——她真正发出去的话都记，下一轮判定才准。
            self._closing_record_out(event, text)
            # P1：与 on_llm_response 同一条口径。note_occurrence 自带 60 秒去重，
            # 两条路径都走到时只算一次。它也是「她多久前开过口」的唯一来源，
            # 所以放在情绪闸门之前（mood 关掉时照样要记）。
            core.note_her_words(user_id, text, is_group=is_group)
            # 素材对账（v3.1.9）：与 on_llm_response 同一条口径。台账里命中的卡会
            # 被删掉，所以两条路径都走到时同一件事只记一次。
            _match_evidence_said(core, user_id, text)
            if not core.mood.readable(user_id, is_group, enabled=cfg.mood_enabled,
                                      in_group=cfg.mood_enabled_in_group):
                return
            # note_spoke 带 90 秒同文去重：on_llm_response 已经记过时这一步是空操作。
            core.mood.note_spoke(user_id, text)
        except Exception as e:
            logger.debug(f"{LOG_PREFIX} 发送前记录她的发言失败: {e}")

    # -------------------- 真实发送成功：提交心智事件 --------------------

    @after_message_sent()
    async def note_mind_sent(self, event: AstrMessageEvent):
        """只在宿主确认真实发送成功后，提交本 turn 预留的心智事件。"""
        try:
            turn_id = _existing_turn_id(event)
            if not turn_id:
                return
            core = await self._core_for_event(event)
            if core is None:
                return
            user_id = self._sender(event)
            if self._is_sibling_peer(event):
                return
            result = event.get_result()
            text = ""
            if result is not None:
                getter = getattr(result, "get_plain_text", None)
                if callable(getter):
                    try:
                        text = str(getter() or "").strip()
                    except Exception:
                        text = ""
            sent_ok = bool(getattr(event, "_has_send_oper", False))
            core.note_mind_outbound(
                user_id, text, turn_id=turn_id, sent_ok=sent_ok
            )
        except Exception as exc:
            logger.debug(f"{LOG_PREFIX} 真实发送后提交心智事件失败: {exc}")

    # -------------------- 兄弟 bot 识别（多 bot 同进程部署） --------------------

    def _known_role_ids(self, exclude: str = "") -> set:
        """本进程里已经见过的其它角色 id（多 bot 同进程部署时的「兄弟」）。

        它们发出来的消息在事件层看起来就是普通用户——另一台 bot 的自发消息、
        被平台回灌过来时，sender 是那台 bot 的 id，不等于本台，所以「跳过自己发的」
        那道闸挡不住。不认出来的话，本台会把兄弟 bot 当成一个陌生用户去回话，
        情绪与身体账上也多出一个人（多 bot 串台）。
        只认本进程见过的 id；跨进程的 bot 认不出，README 里写清了边界。

        v3.0.0（P2-08）：改读进程内维护的 `_known_roles` 集合，不再每条消息直读
        `StateStore.data["roles"]`——那是绕过 RoleScope 的第二个数据访问入口，
        生产 6 个角色每次消息都要构造一遍列表。集合在加载/重载时从状态重建、
        新角色实例创建时增长（见 `_refresh_known_roles` / `_core`）。
        """
        skip = {"default", str(exclude or "")}
        return {rid for rid in self._known_roles if rid and rid not in skip}

    def _is_sibling_peer(self, event: AstrMessageEvent, exclude: str = "") -> bool:
        """这条消息是不是另一台 bot 说的。**唯一判据**，入站与出站记账共用。

        以前只有入站（`on_message` 的 `_known_role_ids`）挡着兄弟 bot，出站
        `note_her_reply` / `capture_reply_on_send` 照记不误：跨 bot 互聊的每一句
        都在改她的情绪、好感与「她说过什么」，而契约的 paths 里还写着这不是人类
        （审核 跨插件契约 12）。两处各判一次必然漂移，所以收成这一个方法。

        判据是「本进程见过的角色 id」∪「护栏见过的 peer id」：前者覆盖同进程
        多角色，后者覆盖跨进程/被回灌的 bot（它们只以 peer 的身份出现过）。
        """
        try:
            uid = str(event.get_sender_id() or "")
        except Exception:
            return False
        if not uid:
            return False
        if uid in self._known_role_ids(exclude=exclude):
            return True
        checker = getattr(self._sibling_guard, "is_known_peer", None)
        return bool(checker(uid)) if callable(checker) else False

    def _remember_sibling_peer(self, event: AstrMessageEvent, peer_id: str) -> None:
        """记下这个会话里最近一次出现的兄弟 bot id（进程内、有界）。

        为什么需要：SiblingChatGuard 的额度键是 (role, peer)，而真人开口那条消息
        里没有 peer 信息。只传 role 就只能清该角色名下**所有** peer 的额度——A 群
        有人说句话，B 群那对 bot 的额度也被放开。这里记「这个会话刚刚在和哪台 bot
        说话」，人一开口就精确清掉那一条链。
        """
        umo = self._umo_of(event)
        peer = str(peer_id or "").strip()
        if not umo or not peer:
            return
        self._sibling_peer_by_umo[umo] = peer
        while len(self._sibling_peer_by_umo) > _SIBLING_PEER_CACHE_MAX:
            # dict 保持排列顺序：先丢最久没更新的那个会话。
            self._sibling_peer_by_umo.pop(next(iter(self._sibling_peer_by_umo)), None)

    def _umo_of(self, event: AstrMessageEvent) -> str:
        """会话标识（umo）；读不到就是空串（额度退回全局一份）。"""
        try:
            return str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:
            return ""

    def _sibling_peer_of(self, event: AstrMessageEvent) -> str:
        """这个会话里最近一次出现的兄弟 bot id；没记录过（或读不到会话）→ 空串。"""
        umo = self._umo_of(event)
        return self._sibling_peer_by_umo.get(umo, "") if umo else ""

    def _sibling_chat_allowed(
        self, role_id: str, peer_id: str, event: AstrMessageEvent
    ) -> bool:
        """这条兄弟 bot 的发言放不放行；同一个 event 只判一次（结论缓存在 extra 上）。

        为什么缓存：`on_llm_request` 在工具循环/重试里会对同一条消息反复触发。每触发
        一次就 `allow()` 一次的话，3 次额度会被**一条**消息吃光（第 2 轮就被自己挡下），
        而实际只发生了一轮对话，额度就白扣了。

        读缓存。取不到 / 框架没有 extra 通道时退回现算——宁可多判一次，也不能不判。
        """
        self._remember_sibling_peer(event, peer_id)
        reader = getattr(event, "get_extra", None)
        if callable(reader):
            try:
                cached = reader(_SIBLING_DECISION_KEY)
            except Exception:
                cached = None
            if cached is not None:
                return bool(cached)
        # 单调时钟：墙钟被回拨后 `now - stamp < window` 会恒真，护栏永久卡死。
        allowed = self._sibling_guard.allow(
            role_id, peer_id, time.monotonic(), self._umo_of(event)
        )
        writer = getattr(event, "set_extra", None)
        if callable(writer):
            try:
                writer(_SIBLING_DECISION_KEY, allowed)
            except Exception:
                pass
        return allowed


    # -------------------- 消息事件监听 --------------------

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """
        监听所有消息，用于更新精力、社交能量、情绪衰减、过程 tick 以及记录 last_message。
        """
        # 每一步单独标注：全部压成一条「消息记账失败」时，情绪没结算、身体没 tick、
        # 过程没推进在日志里长得一模一样，线上根本看不出坏在哪一环（审核 main.py 10）。
        step = "识别消息"
        try:
            role_id = self._self_id(event)
            user_id = self._sender(event)
            if user_id == role_id:
                return
            # 兄弟 bot 的消息不是「用户说了什么」：不记账、也不该改她的情绪/身体。
            # 多台 bot 同进程部署时，另一台 bot 的群发言在事件层就是普通成员，
            # sender 不等于本台，前面那道「跳过自己」挡不住。只认状态里见过的角色 id。
            #
            # 注意分工：兄弟 bot 配额由独立的 `guard_sibling_chat` hook 处理；
            # 这里只做记账隔离，不让 bot 的发言进
            # 情绪/身体账本——她会因为另一个 bot 的话改心情，那才是真串台。
            # 判据与出站记账共用 `_is_sibling_peer`，两边不再各判一次。
            if self._is_sibling_peer(event, exclude=role_id):
                return
            # 真人一开口，机器对机器那条链就该结束：清掉**这一对**的互聊额度。
            # 额度按 (role, peer) 记，而人类消息里没有 peer，所以取「这个会话里
            # 刚刚还在说话的兄弟 bot」。只传 role 的话，A 群有人说话会把 B 群那对
            # bot 的额度一起放开（一条人类消息重开一轮互刷）；传 sender 则什么也
            # 清不到（sender 是人，不是 peer）。
            # 放在空文本/指令早退之前：一条「嗯」或一条指令也是人回来了。
            self._sibling_guard.note_human(
                role_id, self._sibling_peer_of(event), self._umo_of(event)
            )
            is_group = not _is_private_chat(event)
            if not self.engine.environment_allows(not is_group):
                return
            # 「有人在用」要按角色记：闸门全局只有一份，标量会让 A 角色的一句群消息
            # 松开 B 角色的空闲静默，安静的那个角色永远等不到日程（审核 main.py 6）。
            # 位置也从 environment_allows 之前挪到之后：被本插件自己拒答的环境里
            # 来的消息不算「有人跟她说话」，否则这道闸被它自己重置。
            core = await self._core_for_event(event)
            if core is None:
                return
            self.call_gate.note_interaction(role_id=core.role_id)
            arrival_at = core.now_epoch()
            step = "人格关系归属"
            try:
                umo = str(getattr(event, "unified_msg_origin", "") or "")
            except Exception:
                umo = ""
            source = getattr(core, "persona_source", None)
            persona = source.cached_persona_for_umo(umo) if source is not None else None
            identity = persona_relation_identity(persona)
            # 自动认定称呼：只在这个人还没有任何称呼时填一次，之后换名片也不会改口；
            # 用户 /叫我 设过的更碰不到。纯图片消息也带名字，所以放在正文判空之前。
            #
            # 但「认定称呼」本身也是**建档**：auto_nickname 会 set_user 写下昵称与来源。
            # 群聊里情绪层对该用户不可读时（默认 mood_enabled_in_group=false）不写——
            # 否则每个在群里说过话的陌生人都在 state.json 里留一条永久条目，与注入侧
            # 「群里不给陌生人建档」是两条相反的纪律（审核 main.py 4）。
            step = "认定称呼"
            cfg = self._config
            if cfg.auto_nickname and core.mood.readable(
                user_id, is_group, enabled=cfg.mood_enabled,
                in_group=cfg.mood_enabled_in_group,
            ):
                core.mood.auto_nickname(user_id, _sender_name(event))
            # 跨插件联动要知道「TA 叫什么」：`auto_nickname` 是**认定称呼**，名字里
            # 带数字/emoji/装饰的名片过不了校验，于是 Core 什么都留不下，主动消息
            # 那边就永远不知道怎么叫人。这里另存一份「名片名」，只用于称呼参考，
            # 不参与身份认定、也不进聊天注入。
            step = "名片名"
            sender_name = _sender_name(event)
            if sender_name:
                try:
                    core.mood.note_display_name(user_id, sender_name)
                except Exception:
                    pass
            text = (getattr(event, "message_str", "") or "").strip()
            if not text:
                return
            # 指令不是交谈：命中了真指令的消息不进聊天记账。
            # 唤醒标志跟框架一致——只有「这条真会被当指令执行」时才跳过；
            # 群里没 @ 的普通发言（唤醒=False）说「好感度」不会被误伤。
            wake_command = bool(getattr(event, "is_at_or_wake_command", True))
            is_command = _is_command_message(text, wake_command)
            try:
                umo = str(getattr(event, "unified_msg_origin", "") or "")
            except Exception:
                umo = ""
            # 记下这个角色最近在哪个会话说话，并预热一次人设：日程要靠 umo 挑生效人格，
            # 注入要用**角色名**（`char_name`，同步读缓存）。解析是 await 且有 10 分钟
            # 缓存，正常只第一次真的跑。
            step = "人设预热"
            try:
                source = getattr(core, "persona_source", None)
                if source is not None and umo:
                    source.note_umo(core.role_id, umo)
                    if not source.cached_name(core.role_id):
                        await source.persona(core.role_id)
            except Exception as exc:
                # 以前这里是 `pass`：人设预热失败被完全吞掉，症状是「她不知道自己
                # 叫什么」却查不出原因。预热不是主路径，失败照旧不拦这一轮，
                # 但至少留一行可查（审核 L-6）。
                logger.debug(f"{LOG_PREFIX} 人设预热失败，本轮跳过: {exc}")
            step = "记账（情绪/身体/过程）"
            if not is_command and not _event_extra(event, _TIME_CAPTURED_EXTRA, False):
                _set_event_extra(event, _TIME_CAPTURED_EXTRA, True)
                try:
                    gap = _update_conversation_time(core, user_id, umo, arrival_at, identity)
                    if gap is not None:
                        _set_event_extra(event, _TIME_GAP_EXTRA, gap)
                except Exception as exc:
                    logger.debug(f"{LOG_PREFIX} 记录会话间隔失败: {exc}")
            core.on_message(
                user_id, text, is_group=is_group, umo=umo, is_command=is_command,
                user_name=sender_name,
            )
        except Exception as e:
            logger.warning(f"{LOG_PREFIX} 消息记账失败（{step}）: {e}")
            # 现场只在 debug 里留：warning 已经说了坏在哪一环，堆栈给要排查的人。
            logger.debug(f"{LOG_PREFIX} 消息记账失败的堆栈", exc_info=True)