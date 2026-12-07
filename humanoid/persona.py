"""读取 AstrBot 内置人格设定（人设 / Persona），用于日程生成。

日程是「她这个人的一天」，所以它应该由她真正在用的那份人格决定，而不是由插件里一个
写死的性格标签决定——插件里放全局人格配置项在多角色下必然错配：AstrBot 的
unified_msg_origin 格式是 ``platform_id:message_type:session_id``
（core/platform/message_session.py），第一段就是平台适配器实例，而配置画像（含
persona_id）按 ``platform_id::`` 路由到具体角色（core/umop_config_router.py）。
所以按角色记账过的会话来源解析人格，天然就是按角色隔离的。

解析链与 AstrBot 正常聊天完全一致：会话上指定的人格 → 该会话配置画像的默认人格 →
全局默认人格。``[%None]`` 是「这个会话显式不用任何人格」的哨兵，此时返回空人格，
不回退到默认——含义相反。

只使用 Context 上公开的 persona_manager / conversation_manager 属性。
"""

from __future__ import annotations

import inspect
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

# 人设原文注入上限。日程只需要它的身份与生活方式，全文塞进去会顶掉别的内容；
# 按 1200 字算，中文一字一 token，日程 prompt 总量仍在千余 token 量级。
# 人设注入日程 prompt 时的字数上限。
#
# 原来是 1200。日程 prompt 总长约 2300，人设占掉一半以上——而人设里写着外貌、物种、
# 年纪、偏好这些**决定日程长什么样**的东西。写得越细越容易被砍掉尾巴，
# 于是模型只看到「会说话的小马」，看不到「18 岁、有主见、喜欢夜里出去」，
# 排出来的东西自然退回通用模板。
#
# 提到 3000：日程 prompt 本身不长，多给人设一点预算换来的是「按这个人排」而不是
# 「按模板排」。上限仍留着，防止把整本设定书灌进去稀释掉任务本身。
PERSONA_PROMPT_MAX = 3000

# AstrBot 里表示「这个会话显式不使用任何人格」的哨兵值
NO_PERSONA_MARKER = "[%None]"

NO_PERSONA = "该会话显式不用人格"
FALLBACK_SOURCE = "未取到人设"


@dataclass(frozen=True, slots=True)
class Persona:
    """一份生效的人格设定。三个字段都为空表示「没有可用的人设」。"""

    name: str = ""
    prompt: str = ""
    source: str = FALLBACK_SOURCE
    persona_id: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.prompt.strip())

    @property
    def label(self) -> str:
        return self.name or self.source


EMPTY = Persona()


def persona_relation_identity(persona: Any) -> str:
    """Stable resolver persona ID key; unresolved personas stay local."""
    if not isinstance(persona, Persona) or persona.source == NO_PERSONA:
        return ""
    persona_id = str(persona.persona_id or "").strip()
    if not persona_id:
        return ""
    return f"persona-id:{persona_id}"


def truncate(text: str, limit: int = PERSONA_PROMPT_MAX) -> str:
    """按行边界截断人设，避免把一句话切成半截。

    **只返回正文，不追加任何元说明**：以前这里会补一句「（以上是完整人设的开头
    部分。）」。那句是写给读者看的编辑说明，但它拼在人设正文末尾就一起进了
    日程/人格注入——模型读到的是「人设到这里为止，后面还有」这种**关于文本本身的
    指令**，而不是角色是谁。人设正文是「她是谁」，不该夹带「这份文档被截过」的
    元信息（审核 注入取舍 #132）。
    """
    body = str(text or "").strip()
    if len(body) <= limit:
        return body
    cut = body[:limit]
    idx = cut.rfind("\n")
    if idx >= limit // 2:
        cut = cut[:idx]
    return cut.rstrip()


def legacy_persona_relation_identity(persona: Any) -> str:
    """Return the old display-name key only for one-time state migration."""
    if not isinstance(persona, Persona) or persona.source == NO_PERSONA:
        return ""
    name = unicodedata.normalize("NFKC", str(persona.name or "").strip())
    if not name or name.startswith(("（未命名", "(未命名")):
        return ""
    return " ".join(name.split()).casefold()


def _field(persona: Any, key: str) -> str:
    try:
        if isinstance(persona, dict):
            return str(persona.get(key) or "").strip()
        return str(getattr(persona, key, "") or "").strip()
    except Exception:
        return ""


def _to_persona(persona: Any, source: str, persona_id: str = "") -> Persona:
    if not persona:
        return EMPTY
    name = _field(persona, "name")
    prompt = truncate(_field(persona, "prompt"))
    if not prompt and not name:
        # 名字和正文都空 = 没有可用人设，返回**单例**。旧写法会新建一个等值 Persona，
        # 而 `persona()` 用 `is EMPTY` 判空，于是这个「空人设」被当成正常结果缓存
        # 600 秒——一次读盘抖动会让日程在这 10 分钟里全按通用模板排。
        return EMPTY
    if not prompt:
        # 人设存在但正文为空：给个名字用于展示，日程仍按「没有人设」来排。
        return Persona(name=name, prompt="", source=source, persona_id=persona_id)
    return Persona(name=name or "（未命名人设）", prompt=prompt, source=source, persona_id=persona_id)


async def _conversation_persona_id(context: Any, umo: str) -> Optional[str]:
    """取该会话当前对话上设定的人格 id；取不到返回 None。"""
    conv_mgr = getattr(context, "conversation_manager", None)
    if conv_mgr is None or not umo:
        return None
    try:
        cid = await conv_mgr.get_curr_conversation_id(umo)
        if not cid:
            return None
        conv = await conv_mgr.get_conversation(umo, cid)
        return getattr(conv, "persona_id", None) if conv else None
    except Exception:
        return None


async def _call_persona_resolver(
    resolver: Any,
    *,
    umo: str,
    conversation_persona_id: Optional[str],
    platform_name: str,
    provider_settings: Any,
) -> Any:
    """按 AstrBot 实际版本的签名调用 resolve_selected_persona。

    AstrBot 4.30 起该方法收成 keyword-only 的 (umo, platform_name)：会话人格改由
    它自己从 conversation_manager 里读；4.30 之前则是 (umo, conversation_persona_id,
    platform_name, provider_settings) 四件套。老代码把四个 kwarg 全传过去，4.30 上
    会抛 TypeError 被外层 except 吞掉，于是会话级人格静默退回全局默认。这里按签名
    过滤参数，两代 AstrBot 走同一条调用点。
    """
    try:
        params = inspect.signature(resolver).parameters
    except (TypeError, ValueError):
        # 内建对象或装饰过的可调用对象拿不到签名：退回老的四参数形态。
        params = {}
    accepts_var_kw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    candidates = {
        "umo": umo,
        "conversation_persona_id": conversation_persona_id,
        "platform_name": platform_name,
        "provider_settings": provider_settings,
    }
    if accepts_var_kw or not params:
        kwargs = dict(candidates)
    else:
        kwargs = {k: v for k, v in candidates.items() if k in params}
    return await resolver(**kwargs)


async def resolve_persona(context: Any, umo: str = "") -> Persona:
    """解析该会话来源上真正生效的人格。拿不到时返回空 Persona 而不抛错。"""
    mgr = getattr(context, "persona_manager", None)
    if mgr is None:
        return EMPTY

    conv_persona_id = await _conversation_persona_id(context, umo)
    resolver = getattr(mgr, "resolve_selected_persona", None)
    if resolver is not None:
        try:
            resolved = await _call_persona_resolver(
                resolver,
                umo=umo or "::",
                conversation_persona_id=conv_persona_id,
                platform_name="",
                provider_settings=None,
            )
        except Exception:
            resolved = None
        # 旧版返回 (persona_id, persona, force_applied_id, use_webchat_default)；
        # 4.30 起是 (persona_id, persona, use_webchat_special_default) 三元组。
        # 下面只依赖第 1、2 位，对两种形状都成立。
        # 哨兵检查**先看第一个元素**，不看长度与形状：返回值形状一变（列表、1 元组、
        # 或直接给一个 persona_id 字符串），原来那句 `len(resolved) >= 2` 就会把哨兵
        # 整个绕过去，于是「这个会话显式不用人格」被静默换成默认人格——含义正好相反。
        if isinstance(resolved, (tuple, list)):
            first = resolved[0] if resolved else None
        elif isinstance(resolved, str):
            first = resolved
        else:
            first = None
        if first == NO_PERSONA_MARKER:
            return Persona(name="", prompt="", source=NO_PERSONA)
        if isinstance(resolved, (tuple, list)) and len(resolved) >= 2 and resolved[1]:
            return _to_persona(resolved[1], "会话生效人格", str(resolved[0] or ""))

    default_getter = getattr(mgr, "get_default_persona_v3", None)
    if default_getter is not None:
        try:
            return _to_persona(await default_getter(umo or None), "默认人格")
        except Exception:
            pass

    return _to_persona(getattr(mgr, "selected_default_persona_v3", None), "默认人格")


# 人设可能在面板里被改，缓存太久会让改完要等到明天才生效；日程一天只生成 1~2 次，
# 10 分钟的缓存既挡掉重复解析又足够跟上手改完重跑一次 /重置日程。
PERSONA_CACHE_SECONDS = 600.0


@dataclass
class _Entry:
    persona: Persona = field(default_factory=lambda: EMPTY)
    at: float = 0.0
    umo: str = ""


class PersonaSource:
    """按角色解析并缓存生效人格。

    代表会话来源（umo）由消息记账进来：一个角色可能同时在好几个群里说话，
    日程需要的是「她这个人是谁」，取最近互动过的那个会话上生效的人格就够。
    角色刚创建、还没收到过任何消息时 umo 为空，`resolve_persona` 会落到全局默认人格。
    """

    def __init__(
        self,
        context: Any,
        logger: Any = None,
        time_source: Callable[[], float] = time.time,
        ttl: float = PERSONA_CACHE_SECONDS,
    ) -> None:
        self._context = context
        self._log = logger
        self._time = time_source
        self._ttl = ttl
        self._umos: dict[str, str] = {}
        self._cache: dict[str, _Entry] = {}
        self._umo_cache: dict[str, _Entry] = {}

    def restore(self, role_id: str, umo: Any) -> None:
        """从持久状态里恢复代表会话（重启后第一条消息之前也能用人格生成日程）。"""
        text = str(umo or "").strip()
        if text and not self._umos.get(str(role_id)):
            self._umos[str(role_id)] = text

    def note_umo(self, role_id: str, umo: Any) -> bool:
        """记下该角色最近互动的会话来源。返回是否发生了变化（变了要重解人格）。"""
        text = str(umo or "").strip()
        key = str(role_id)
        if not text or self._umos.get(key) == text:
            return False
        self._umos[key] = text
        self._cache.pop(key, None)
        return True

    def umo_for(self, role_id: str) -> str:
        return self._umos.get(str(role_id), "")

    async def persona_for_umo(self, umo: Any, *, refresh: bool = False) -> Persona:
        """Resolve an exact UMO independently of the role's latest session."""
        text = str(umo or "").strip()
        entry = self._umo_cache.get(text)
        if not refresh and entry and self._time() - entry.at < self._ttl:
            return entry.persona
        try:
            persona = await resolve_persona(self._context, text)
        except Exception as exc:
            if self._log is not None:
                self._log.warning(f"[humanoid_core] 人格设定读取失败，按无设 persona 排: {exc}")
            return EMPTY
        if persona != EMPTY:
            self._umo_cache[text] = _Entry(persona=persona, at=self._time(), umo=text)
        return persona

    async def persona_for_event(self, role_id: str, umo: Any) -> Persona:
        """Resolve this event's exact UMO and cache it only if still current."""
        key = str(role_id)
        text = str(umo or "").strip()
        if not text:
            return EMPTY
        self.note_umo(key, text)
        persona = await self.persona_for_umo(text)
        if self._umos.get(key, "") == text and persona != EMPTY:
            self._cache[key] = _Entry(persona=persona, at=self._time(), umo=text)
        return persona

    def cached_persona_for_umo(self, umo: Any) -> "Persona | None":
        text = str(umo or "").strip()
        entry = self._umo_cache.get(text)
        if entry is None or self._time() - entry.at >= self._ttl:
            return None
        return entry.persona

    async def persona(self, role_id: str) -> Persona:
        key = str(role_id)
        umo = self._umos.get(key, "")
        entry = self._cache.get(key)
        if entry and entry.umo == umo and self._time() - entry.at < self._ttl:
            return entry.persona
        try:
            persona = await self.persona_for_umo(umo)
        except Exception as exc:  # 解析失败不影响生成日程，按「没有人设」排
            if self._log is not None:
                self._log.warning(f"[humanoid_core] 人格设定读取失败，日程按无设 persona 排: {exc}")
            # **失败不写缓存**：一次瞬时故障不该变成接下来 10 分钟的「没有人设」。
            return EMPTY
        if persona == EMPTY:
            # 解析**没拿到任何人设**（管理器还没就绪、读盘抖动、返回形状变了）——
            # 这里必须按**值**比较，不能按对象身份：任何等值的空人设（别的路径新建的
            # `Persona()`）都不该被缓存 600 秒，否则一次瞬时故障会变成 10 分钟的
            # 通用模板日程。显式「不用人格」有自己的 source，是成功结果，照常缓存。
            return EMPTY
        if self._umos.get(key, "") == umo:
            self._cache[key] = _Entry(persona=persona, at=self._time(), umo=umo)
        return persona

    def cached_persona(self, role_id: str) -> "Persona | None":
        """只读缓存拿**整个** Persona（含正文），没预热过返回 None。

        `cached_name` 只能给名字；要抽人设正文里的自称就得拿这个。同步读缓存，
        不触发任何 IO——`char_name()` 在注入热路径上，每条消息都会调一次。
        """
        entry = self._cache.get(str(role_id))
        return entry.persona if entry is not None else None

    def cached_name(self, role_id: str) -> str:
        """只读缓存，拿**人设里的角色名**。没预热过就返回空串。

        注入里用她的名字而不是「她」：模型在 system_prompt 里已经认了「你叫小雨」，
        看到「小雨今天有点累」会直接对上自己，而「她今天有点累」是旁白——它会以为在
        转述别人的事。取名字必须是同步的（`build_injection` 在热路径上），
        所以只读缓存、不解析；预热在 main 的 async 钩子里做。
        """
        entry = self._cache.get(str(role_id))
        if entry is None:
            return ""
        name = str(entry.persona.name or "").strip()
        if not name or name.startswith("（未命名"):
            return ""
        return name

    def invalidate(self, role_id: str = "") -> None:
        if role_id:
            self._cache.pop(str(role_id), None)
        else:
            self._cache.clear()
            self._umo_cache.clear()
