"""单个角色的完整 Core 实例。"""

from __future__ import annotations

import asyncio
import random
import re
import time
from typing import Any, Mapping, Optional

from .state import seed_cycle_day
from . import psyche as _psyche
from . import __version__
from . import decision as _decision
from . import experience as _experience
from . import goals as _goals
from . import self_model as _self_model
from . import prompt_blocks as _prompt_blocks
from . import body_voice as _body_voice
from . import life_log
from . import ccb as _ccb
from . import intimate_bridge as _intimate
from . import outfit
from . import species
from .clock import Clock, format_state_timestamp
from .diagnostics import note_reason
from .config import HumanoidConfig
from .link import SocialSignals, build_contract
from .llm import LLMGateway, ProviderResolver
from .prompt_builder import PromptBuilder, sanitize_name
from .role_scope import RoleScope
from .services.energy import EnergyService
from .services.mood import MoodService
from .services.process import ProcessService
from .services.schedule import ScheduleService
from .services.social import SocialEnergyService
from .services.weather import WeatherService
from .services.behavior import BehaviorService
from .services.soma import SomaService
from .services import relationships
from .slots import slot_sleeps

LOG_PREFIX = "[humanoid_core]"

# 状态页的标签列宽（`/你的状态` 与 `/亲密状态` 共用一套排版：列对齐比 emoji 好读）。
STATUS_LABEL_WIDTH = 12


def _status_row(label: str, value: str, note: str = "") -> str:
    """状态面板的一行：标签左对齐 + 值 + 可选中文备注。

    做成模块级是为了让 `/亲密状态` 与 `/你的状态` 的「亲密」段**共用同一套排版**
    ——两处各写一份 `ljust` 的话，改一次列宽就会有一处对不齐。
    """
    base = f"  {label.ljust(STATUS_LABEL_WIDTH)}{value}"
    return f"{base}  {note}" if note else base

# 「自主拟人社交」对接状态的**唯一**词表。`link.SocialSignals.status()` 只会给出这五种，
# 而原来 `body_lines()` 与 `status_lines()` 各写一份：一份漏了 no_data_root（落到「状态未知」），
# 另一份措辞完全不同（「已装，正在联动」vs「已对接（信号在读）」）。同一个事实在两个面板上
# 说两句话，用户没法判断哪个是真的。改词只改这一处。
_SOCIAL_STATE_LINES = {
    "fresh": "已对接（信号在读）",
    "stale": "信号超时未刷新，暂不采信",
    "never_written": "装了但还没写过信号（等它跑一轮）",
    "no_data_root": "未装 / 没有数据目录",
    "not_installed": "未安装（本插件单独也能跑）",
}


def _social_state_line(state: Any) -> str:
    """对接状态的一句话说法。认不出的状态说「状态未知」，不把英文原文吐到中文面板上。"""
    key = ""
    if isinstance(state, dict):
        key = str(state.get("state", "") or "").strip("-")
    return _SOCIAL_STATE_LINES.get(key, "状态未知")

# 过期用户数据清理的扫描间隔。只需每小时一次：retention 以天为单位，扫得更勤没有收益。
MAINTENANCE_INTERVAL_SECONDS = 3600.0

# 指令词：名字里不该出现它们，出现了就说明存进来的是整条指令。
_COMMAND_WORDS = ("参照名称", "拟人", "设置")


def strip_command_words(value: str) -> str:
    """把「拟人 参照名称 娜莉灵」剥成「娜莉灵」。

    这条指令的正确入参是 `/拟人 参照名称 娜莉灵`，剥掉指令词之后只剩名字。历史上
    有人（或某个客户端自动补全）把整条指令当成了参数，于是 `char_name_override` 存成了
    `拟人 参照名称 娜莉灵`，每一轮注入都写成「只有拟人 参照名称 娜莉灵和TA」。

    只剥**开头**的指令词，反复剥到剥不动为止；名字中间出现的同名词不动
    （「拟人」出现在名字中间是用户自己的选择）。
    """
    text = str(value or "").strip()
    changed = True
    while changed:
        changed = False
        for word in _COMMAND_WORDS:
            if text.startswith(word):
                text = text[len(word):].strip()
                changed = True
    return text


class _EngineCompat:
    def __init__(self, core: "HumanoidCoreInstance"):
        self._core = core

    def reset_state(self):
        """重置身体状态，并为精力与生理周期生成新的随机起点。"""
        energy = self._core.energy.reset()
        social = self._core.social.reset()

        # 不再固定回第 1 天（经期）。每次手动重置都在完整周期内重新抽取起点。
        cycle_length = max(1, int(self._core.config.cycle_length))
        import random
        cycle_day = random.randint(1, cycle_length)
        cycle_day = self._core.energy.reset_cycle(cycle_day)
        return energy, social, cycle_day


# 从人设正文里找「她叫什么」。
#
# 这里不叠正则——试过，两个方向都不行：
#   · 只认「你是X」会把「你是一个温柔体贴的女孩子」整个当成名字；
#   · 剥量词之后「温柔体贴的女孩子」还是像名字，因为中文里形容词连缀和名字长得一样。
# 所以改成**按顺序抽词 + 逐个否决**，判据写在明处，改起来一眼能看懂。

# 「你是/你叫/我是/我叫」后面的候选，只能是这些字（人名里出现的）
_NAME_CHARS = re.compile(r"^[\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9·\-]{0,11}$")

# 抽候选：取「你是」后面到第一个标点为止的那一串
# 抽候选。四种写法都要覆盖（少一种就漏一条真实人设）：
#   「你是X」「你叫X」「我的名字是X」「名字是X」
# 前面不再要求句首——「你叫小白，今年刚搬」这种写在行中间的也会被抓到，
# 而行首要求会把「我叫阿澄」在多行人设里的第二行漏掉。
_NAME_PICK = re.compile(
    r"(?:你|我)(?:的)?(?:的名字是|的名字叫|名字是|名字叫|是|叫)?\s*"
    r"([^\n，,。、；;：:！？!?\s]{1,14})"
)
# 「名字是X」没有主语，单独一条
_NAME_PICK_BARE = re.compile(
    r"名字(?:是|叫)[\s「\"\u201c]*([^\n，,。、；;：:！？!?\s]{1,14})"
)

# 抽到之后要否掉的：量词开头、通用词、纯描述
_NAME_QUANTIFIER = re.compile(r"^(?:一|这|那|每|某)(?:个|只|位|名|条|张|头|匹|棵|朵|把|双|对|群|种|位)?")
_NAME_STOP = {
    "助手", "机器人", "AI", "ai", "学生", "老师", "女孩", "男孩", "女生", "男生",
    "普通", "温柔", "体贴", "内向", "外向", "活泼", "安静", "普通人",
    "人工", "智能", "虚拟", "二次元", "角色", "人物", "人", "猫", "狗", "马", "龙",
}

# 名字不该以这些收尾——那是形容/副词结构（「安静的」「像你的」）
_NAME_TAIL_BAD = re.compile(r"(的|地|着|般|一样|似的|风格|样子|脾气|性格)$")

# 名字里出现这些字，多半是把描述句整个吃进来了
_NAME_DESC_WORDS = ("的", "很", "非常", "有点", "特别", "比较", "而且", "并且")

# 天气服务给的是格式化好的字符串（「多云 🌡️ 12°C」/「天气：多云，气温 12℃」），
# 数值在解析那一刻就丢了；这里统一解析一次。
_TEMP_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*[℃°]")


def _name_from_text(text: str) -> str:
    """从人设正文里抽一个像名字的词。抽不到就返回空串。"""
    head = str(text or "")[:400]
    for pattern in (_NAME_PICK, _NAME_PICK_BARE):
        for m in pattern.finditer(head):
            raw = (m.group(1) or "").strip("「」\"'\u201c\u201d ")
            if not raw:
                continue
            # 「一个温柔体贴的女孩子」：量词开头的一律不是名字
            if _NAME_QUANTIFIER.match(raw) and len(raw) > 2:
                continue
            # 描述句特征词
            if any(w in raw for w in _NAME_DESC_WORDS):
                continue
            if not _NAME_CHARS.match(raw):
                continue
            if raw in _NAME_STOP or _NAME_TAIL_BAD.search(raw):
                continue
            if len(raw) < 1:
                continue
            return raw
    return ""


class HumanoidCoreInstance:
    def __init__(
        self,
        role_id: str,
        state_store,
        config_provider,
        logger: Any,
        stop_event: asyncio.Event,
        resolver: ProviderResolver,
        gateway: LLMGateway,
        fetch_json=None,
        data_root: Any = None,
        persona_source=None,
    ):
        self.role_id = role_id
        self.version = __version__
        self._state_store = state_store
        self._config_provider = config_provider
        self._log = logger
        self._stop_event = stop_event
        # 后台任务表与启动标志必须在**任何可能走到 `_spawn_background` 的构造步骤之前**
        # 就位：日程服务拿的就是这个绑定方法，构造链里已经有几条路径会调它。
        self._tasks: set[asyncio.Task] = set()
        # v4.2.0：亲密记忆的待写队列。写库要等记忆桥接可用，而收场发生在
        # 情绪读路径上（不能在那里 await 跨插件 IO）——这里只入队，真正的
        # 写回由主插件在已注册的请求钩子里做，失败就留在队里下一条消息再补。
        self._intimacy_memory_queue: list[dict[str, Any]] = []
        self._intimacy_memory_warned = False
        # 补写钩子：写库要跨插件（记忆桥在 main 层），Core 自己只提供时机。
        # 由 main 在启动时注册；None = 没人接，队列照旧落盘等请求钩子。
        self._intimacy_flusher: Optional[Callable[..., Any]] = None
        self._started = False
        self._rebasing = False
        self._fetch_json = fetch_json
        self.persona_source = persona_source
        self.last_activity: Optional[float] = None
        # 契约重建的输入摘要与上次重建时刻（P2-06 / P2-07）：见 refresh_contract。
        self._contract_digest: tuple | None = None
        self._contract_built_at = 0.0

        self.resolver = resolver
        self.gateway = gateway

        self._scope = RoleScope(state_store.data, role_id, state_store.mark_dirty)
        self._scope.set_mark_dirty(state_store.mark_dirty)
        # 队列落盘（v4.3.0）：重启 / 崩溃后仍能补写；以前只活在进程里。
        self._load_intimacy_queue()

        # 时区按角色分离：这个 bot 单独设过城市就用它自己的，没设过才用全局配置。
        # 两个机器人各改各的，互不影响。
        self.clock = Clock(lambda: self.config, self._city_override)


        # 新角色的生理周期不能永远从第 1 天（经期）开始：按创建当天错开一个起点，
        # 否则多角色下每一个都是同一个人同一天，且 v2.13.2 从未推进过周期。
        if self._scope.get_self("current_cycle_day") is None:
            cfg = self.config
            self._scope.update_self(
                current_cycle_day=seed_cycle_day(self.clock.today_str(), max(1, int(cfg.cycle_length))),
                last_cycle_update=self.clock.today_str(),
            )

        self.schedule = ScheduleService(
            self._scope,
            config_provider,
            self.clock,
            self._spawn_background,
            logger,
            persona_provider=self._persona_for_schedule,
            body_provider=self._schedule_body,
            world_provider=self._schedule_world,
        )
        self.schedule.set_resolver_gateway(resolver, gateway)
        # 重启后、第一条消息到来之前也要能按人设生成日程：把上次记账的代表会话先恢复。
        if persona_source is not None:
            persona_source.restore(role_id, self._scope.get_self("last_umo", ""))
        # 人设可能换了 → 之前自动补的名字作废，下次重新从新的人设里取。
        # **只在人设真的换了时**才清：原来每次构造都无条件 `set_self("char_name_auto","")`，
        # 插件一重载就白清一次（顺带把状态标脏），下一轮注入再从人设正文里重跑一遍正则。
        self._forget_stale_char_name()

        # 身体（生理层）的日程与天气都是惰性取数，避开构造顺序上的环形依赖。
        # 时间源统一走 `now_epoch()`：身体积分跟她的钟（含角色级城市覆盖）同源，
        # 不再各自读系统钟——否则冻结/换时区的场合会出现两台钟各走各的。
        self.soma = SomaService(
            self._scope,
            config_provider,
            self.clock,
            schedule_provider=lambda: self.schedule.current_slots(),
            weather_provider=lambda: self.weather.snapshot(),
            time_source=self.now_epoch,
        )
        self.schedule.on_install = self._on_schedule_installed

        # 精力由日程驱动，所以 schedule_provider 必须递进去；v2.13.2 漏了这个参数，
        # 导致 _compute_delta 直接返回 0，精力从早到晚纹丝不动。
        self.energy = EnergyService(
            self._scope,
            config_provider,
            self.clock,
            lambda: self.schedule.current_slots(),
            logger,
            body_provider=lambda: self.soma if self.config.soma_enabled else None,
        )

        self.mood = MoodService(
            self._scope,
            config_provider,
            self.clock,
            self._spawn_background,
            gateway=self.gateway,
            logger=logger,
            time_source=self.now_epoch,
        )
        self.social = SocialEnergyService(self._scope, config_provider, self.clock, logger)
        self.weather = WeatherService(
            self._scope, config_provider, self.clock, fetch_json, logger
        )

        self.behavior = BehaviorService(self)

        # 过程（她手上这件事）：按当前日程段生成，并在段与段之间换锚点。
        # 必须在 `self.schedule` 之后构造——它读日程拿「现在这一段是什么事」。
        # 以前这个服务**全项目零实例化**：类写在文件里、配置项不存在、状态键没人读。
        self.process = ProcessService(
            self._scope,
            config_provider,
            self.clock,
            self.schedule,
            # 人设特质：夜猫子/懒散/勤快决定过程模板的取向（C5）。同步读缓存，
            # 不在这里触发任何 IO；拿不到人设时返回 None，行为与旧版完全一致。
            traits_provider=self._persona_traits,
        )

        # 社交层写回的信号（它替她主动开过口、被谁冷落了几次）。只读，文件不在就是没联动。
        self.signals = SocialSignals(lambda: data_root)

        self.prompt_builder = PromptBuilder(self)
        self.engine_compat = _EngineCompat(self)

        # 叙事心理层（psyche）：增强，不替换。写在 state.json 旁边，
        # 各角色各一份心理库；生成器复用日程的模型链/保留额度。
        # 整块 fail-open：心理层坏了不影响身体、日程、情绪与回复。
        def _psyche_persona_sync():
            # 用缓存快照，不能在后台生成里 await；persona_source 还没起来就空串。
            src = getattr(self, "persona_source", None)
            if src is None:
                return ""
            snap = src.cached_persona(self.role_id)
            return str(getattr(snap, "prompt", "") or "")

        try:
            psy_dir = self._state_store.path.parent
            self.psyche_store = _psyche.PsycheStore(psy_dir, self.role_id,
                                                    config_provider=config_provider)
            self.psyche_writer = _psyche.PsycheWriter(
                self.psyche_store,
                self.gateway,
                config_provider,
                persona_provider=_psyche_persona_sync,
                logger=logger,
                time_source=self.now_epoch,
            )
        except Exception as exc:
            self.psyche_store = None
            self.psyche_writer = None
            logger.warning(f"{LOG_PREFIX} 心理层初始化失败，本角色不带叙事心理: {exc}")

        # ── 个人主体层（v3.1.66）：她自己是谁 / 想做什么 / 经历过什么 ──
        # 与 psyche 分开的原因（用户 2026-12-04 指定）：psyche 是**用户级**的心里账
        # （她跟这个人之间），主体层是**角色级**的（换谁跟她聊她都是她）。
        # 存储也分开：SelfModel/Goals 落在 roles[role]["self"]，经历独立 jsonl。
        # 整块 fail-open：主体层坏了不影响身体、日程、情绪与回复。
        self.self_store = None
        self.goals_store = None
        self.experience_store = None
        self.decision_store = None
        self.self_writer = None
        try:
            self_dir = self._state_store.path.parent
            self.self_store = _self_model.SelfStore(
                self._scope, self.role_id,
                config_provider=config_provider, logger=logger,
            )
            self.goals_store = _goals.GoalsStore(
                self._scope, self.role_id,
                config_provider=config_provider, logger=logger,
            )
            self.experience_store = _experience.ExperienceStore(
                self_dir, self.role_id,
                config_provider=config_provider, logger=logger,
                time_source=self.now_epoch,
            )
            self.decision_store = _decision.DecisionStore(
                self._scope, self.role_id,
                config_provider=config_provider, logger=logger,
            )
            self.self_writer = _self_model.SelfWriter(
                self.self_store,
                gateway=self.gateway,
                config=config_provider,
                persona_provider=_psyche_persona_sync,
                experience_provider=self._reflect_experience_cards,
                goals_provider=self._reflect_goal_cards,
                decision_sink=self._decision_sink,
                logger=logger,
                time_source=self.now_epoch,
            )
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 个人主体层初始化失败，本角色不带自我认知: {exc}")

        self._rebase_after_move()

    def _city_override(self) -> str:
        """这个机器人单独设的城市（空 = 没单独设，跟全局配置）。Clock 靠它实现时区分离。"""
        return str(self._scope.get_self("tz_city_override", "") or "")

    def _rebase_after_move(self) -> None:
        """换了城市 = 换了时区：把那些按旧城市钟点记的量重新起算。

        `last_update` 与 `_last_weather_fetch` 存的是 `%Y-%m-%d %H:%M:%S` 这样的墙上时间，
        读回来时附的是**当前**时区（`parse_state_timestamp`）。于是从北京改到东京会把
        15:20 读成东京的 15:20，凭空多出/少掉几个小时：精力会按不存在的区间重算一遍，
        天气可能提前或延后一小时重取。量不大，但错得看不见，所以当场抹平。

        这里取的是**生效城市**（`clock.city`）：角色单独设了就是它自己的，没设才是全局。
        因此只改某一个机器人的城市时，只有它会 rebase，另一个不受影响。

        **从 `now_epoch()` 随时自查**，而不只在构造与 `/拟人 设置 城市` 时调一次：
        管理员在**面板**上改全局 `timezone_city` 时不会经过 `set_city_override`，
        旧代码就完全不知道时区变了（`/拟人 诊断` 也不会报），于是下一次精力结算会按新
        时区去解释旧时区写的墙上时间，可能凭空来一次「新的一天」——精力 20 突然跳到 80。
        """
        if self._rebasing:
            # `now_epoch()` 每次都会调到这里，而下面的精力结算又会读钟；留一道闸，
            # 免得将来某条取值链把两者接成一个环。
            return
        current = self.clock.city
        stored = str(self._scope.get_self("tz_city", "") or "")
        if stored == current:
            return
        self._rebasing = True
        try:
            if stored:
                now = self.clock.now()
                # 换锚点**之前**先把旧时区那一段精力结清：直接覆写 `last_update`
                # 等于把「旧钟点 → 现在」整段（跨时区时可能是十几个小时）丢掉，
                # 那段时间她既不消耗也不恢复。
                try:
                    self.energy.advance()
                except Exception as exc:
                    if self._log:
                        self._log.debug(f"{LOG_PREFIX} 换城市前结算精力失败: {exc}")
                self._scope.update_self(
                    last_update=format_state_timestamp(now),
                    _last_weather_fetch="",
                )
                if self._log:
                    self._log.info(
                        f"{LOG_PREFIX} 角色 {self.role_id} 所在城市由「{stored}」改为「{current}」："
                        "精力与天气的计时已按新时区重新起算"
                    )
            self._scope.set_self("tz_city", current)
        finally:
            self._rebasing = False

    def set_city_override(self, city: str) -> str:
        """单独设这个机器人的城市（`/拟人 设置 城市` 走这里）。

        传空串或「默认/清除」意思的词 = 取消单独设置，回到跟随全局配置。
        写完立即 rebase，让精力与天气计时按新时区起算。返回生效城市（展示用）。
        """
        value = str(city or "").strip()
        if value in ("", "默认", "清除", "跟随全局", "全局"):
            self._scope.set_self("tz_city_override", "")
        else:
            self._scope.set_self("tz_city_override", value)
        self._rebase_after_move()
        return self.clock.city

    # ── 穿搭（humanoid/outfit.py）──────────────────────────────

    def outfit_override(self) -> str:
        """这个机器人单独设的穿搭（空 = 没单独设，跟全局配置）。"""
        return str(self._scope.get_self("outfit_override", "") or "")

    def set_outfit_override(self, text: str) -> str:
        """单独设这个机器人的穿搭（`/拟人 设置 穿搭` 走这里）。

        传空串或「默认/自动/清除」意思的词 = 取消单独设置，回到自动（按人设判物种）。
        """
        value = str(text or "").strip()
        if value in ("", "默认", "自动", "清除", "跟随全局", "全局"):
            self._scope.set_self("outfit_override", "")
        else:
            self._scope.set_self("outfit_override", value[:200])
        return self.outfit_override()

    def outfit_scene(self, temp_c: float | None = None) -> str:
        """此刻的场景（睡/洗/出门/冷/不适/居家），给穿搭用。

        `temp_c` 由调用方传进来（`outfit_text` 每条只解析一次天气）；不传就自己取。
        """
        event = ""
        try:
            slot = self.schedule.current_slot() or {}
            event = str(slot.get("event", "") or "")
        except Exception:
            event = ""
        asleep = False
        discomfort = 0.0
        try:
            snap = self.soma.snapshot()
            asleep = float(snap.get("asleep", 0.0) or 0.0) >= 1.0
            discomfort = float(snap.get("discomfort", 0.0) or 0.0)
        except Exception:
            pass
        if temp_c is None:
            temp_c = self.weather_temp_c()
        phase = -1
        try:
            day = int(self._scope.get_self("current_cycle_day", 1) or 1)
            phase = int(self.config.cycle_phase_index(day))
        except Exception:
            phase = -1
        return outfit.scene_of(
            event=event, asleep=asleep, temp_c=temp_c,
            discomfort=discomfort, cycle_phase=phase,
        )

    def _persona_text(self) -> str:
        """同步读缓存里的人格正文（注入热路径上不能走 async）。"""
        src = getattr(self, "persona_source", None)
        if src is None:
            return ""
        try:
            snap = src.cached_persona(self.role_id)
        except Exception:
            return ""
        return str(getattr(snap, "prompt", "") or "")

    def _persona_traits(self):
        """从缓存人设里识别生活特质（C5：过程模板按「她是不是勤快」选）。

        同步、无 IO：过程服务在后台 tick 里会反复问，不能让它触发人格解析。
        人设还没预热 / 正文为空 / 解析失败 → None（过程服务走默认模板，行为同旧版）。
        """
        try:
            from .traits import detect

            text = self._persona_text()
            if not text.strip():
                return None
            return detect(text)
        except Exception:
            return None

    def weather_temp_c(self) -> float | None:
        """天气快照里的数值气温（℃）；拿不到（没开 / 没取到 / 只是说明书）返回 None。

        天气服务给的 `env`/`weather` 是**格式化好的字符串**，数值在解析时就丢了。
        这里解析一次、给场景判定与穿搭共用：原来只在场景判定里抠一次正则，现在
        穿搭也要用温度，不该各自再抠一遍。
        """
        try:
            snap = self.weather.snapshot() or {}
        except Exception:
            return None
        if snap.get("notice"):
            return None
        text = str(snap.get("env") or snap.get("weather") or "")
        match = _TEMP_RE.search(text)
        if not match:
            return None
        try:
            return float(match.group(1))
        except (TypeError, ValueError):
            return None

    def outfit_text(self) -> str:
        """此刻穿着（未格式化）。关掉 / 判不出来 → 空串。

        四蹄的身体不穿衣服（v3.1.37）：物种档案判成四蹄（小马 / 半人马 / 带四蹄的兽形）
        时直接返回空串，后面的感官细节也就不会再说「腿上有点凉」「领口有点闷」。
        兽形（爪兽 / 鳞甲）同理：它们也不穿衣服，这里给「没穿衣服」，别让穿搭层把它判成
        「日常便服」——狼穿便服是最直白的一种出戏。人形兽类（半龙人 / 人鱼这类有手的）
        反过来：穿搭层可能把它们判成兽形而给「没穿衣服」，那不是她们的样子，这里退回
        不注入。判不出来照旧按人写，别在信息不足时把穿搭整条砍掉。
        """
        body = species.BODY_HUMAN
        try:
            sp = self.species_profile()
            body = species.profile_body(sp)
            if body == species.BODY_HOOF:
                return ""
            if body in (species.BODY_PAW, species.BODY_SCALE):
                return "没穿衣服"
        except Exception:
            body = species.BODY_HUMAN
        cfg = self.config
        if not cfg.outfit_enabled:
            return ""
        try:
            preset = self.outfit_override() or cfg.outfit_preset
            temp_c = self.weather_temp_c()
            kwargs = dict(
                preset=preset,
                name=self.char_name(),
                persona=self._persona_text(),
                scene=self.outfit_scene(temp_c),
                scene_variation=cfg.outfit_scene_variation,
            )
            try:
                # 把气温当**数值**传下去，别让 outfit 自己再从格式化串里抠正则。
                text = outfit.resolve(temp_c=temp_c, **kwargs)
            except TypeError:
                # `outfit.resolve` 还没接受 temp_c（另一条改动线）：退回旧签名，
                # 别让一个多出来的关键字把整条穿搭弄没。
                text = outfit.resolve(**kwargs)
            if body == species.BODY_HUMAN and text == "没穿衣服":
                # 人形身体 + 穿搭层判成兽形：她其实穿得了衣服，只是没写穿什么。
                return ""
            return text
        except Exception:
            return ""

    def outfit_line(self) -> str:
        """注入用的一句话「她穿着：…」；空串 = 不注入。"""
        return outfit.line(self.outfit_text())

    def outfit_info(self) -> dict:
        """面板/诊断用：识别到的种类、来源、当前穿着。"""
        cfg = self.config
        if not cfg.outfit_enabled:
            return {"enabled": False, "kind": "", "source": "关", "text": ""}
        preset = self.outfit_override() or cfg.outfit_preset
        persona = self._persona_text()
        kind = outfit.detect_kind(self.char_name(), persona)
        if preset:
            source = "手写（本角色）" if self.outfit_override() else "手写（全局）"
        elif outfit.persona_clothing(persona):
            # 面板要说实话：这句话是**人设里写的**，不是按物种自动挑的
            # （联动 状态与人设 7：以前一律显示「不注入」，而实际注入了）。
            source = "人设（原文）"
        elif kind:
            source = f"自动（按物种：{kind}）"
        else:
            source = "无（判不出她是什么，不注入）"
        return {"enabled": True, "kind": kind, "source": source, "text": self.outfit_text()}

    def char_name(self) -> str:
        """注入里代表角色的那个名字。

        三级，**都不用管理员动手**：

        1. 管理员 `/拟人 参照名称` 显式设的（保底手段，通常用不上）；
        2. AstrBot 那边缓存的角色名（人设面板里填的那个）；
        3. 人设正文里写了自称（「你是小马利亚」「我的名字是林小满」）→ **自己取出来记下来**。
        抽不到就还是空串，注入退回「她」——**不用 role_id 顶上**，那是内部标识不是名字。

        第 3 条是补上的。原来拿不到就返回空串，注入退回「她」——功能不受影响，
        但代入感弱一大截，而且要多一个管理员指令才能补。这里让它自己选一次：人设的
        正文里如果有「你是叫X」这类自述就用它，否则用角色自己的会话名，最后才退回角色 ID
        的可读部分。取到的名字写进 `char_name_auto`，面板上看得见是谁、什么时候补的。
        """
        try:
            override = str(self._scope.get_self("char_name_override", "") or "").strip()
        except Exception:
            override = ""
        if override:
            # 自愈：老版本可能把整条指令当成名字存了下来（`拟人 参照名称 娜莉灵`），
            # 于是每一轮注入都写成「只有拟人 参照名称 娜莉灵和TA」。这里剥掉指令词，
            # 剥出东西就顺手写回去——不用管理员再下一条指令。
            cleaned = strip_command_words(override)
            if cleaned != override:
                if cleaned:
                    try:
                        self._scope.set_self("char_name_override", cleaned)
                    except Exception:
                        pass
                    return cleaned
                # 整串都是指令词：等于没设，落到下面跟随人设。
            else:
                return override
        source = getattr(self, "persona_source", None)
        if source is not None:
            try:
                cached = str(source.cached_name(self.role_id) or "").strip()
            except Exception:
                cached = ""
            if cached:
                return cached
        # 已经补过一次就直接用，别每条消息重跑一遍正则。
        # `char_name()` 在注入热路径上（每条消息一次），而人设不会每条都变。
        try:
            memo = str(self._scope.get_self("char_name_auto", "") or "").strip()
        except Exception:
            memo = ""
        if memo:
            return memo
        auto = self._auto_char_name()
        if auto:
            try:
                self._scope.set_self("char_name_auto", auto)
                label = self._persona_label_cached()
                if label:
                    # 记下这个名字是从哪份人设里抽出来的，人设换了才作废。
                    self._scope.set_self("char_name_auto_from", label)
            except Exception:
                pass
        return auto

    def _auto_char_name(self) -> str:
        """自动取名：只从人设正文里抽自称的名字。

        **抽不到就返回空串**，不用 role_id 顶上。role_id 是内部标识（`bot1`、
        `100000001` 这种），拿它当名字会让注入变成「（bot1的内心：心里有点堵）」
        ——比不补更糟：不补的时候注入退回「她」，那是对的。

        这里必须走**同步的缓存读取**（`cached_persona`），不能调 async 的
        `persona_source.persona()`：`char_name()` 在注入热路径上，每条消息都会调一次。
        第一版就是调了 async 那个——拿到的是协程对象，`getattr(coro, "prompt")` 永远
        是空，于是自动补名**从来没生效过**，还留下一堆未 await 的协程。
        """
        try:
            snap = self.persona_source.cached_persona(self.role_id) if self.persona_source else None
        except AttributeError:
            # 老的 persona 源没有缓存读取接口，退回只取名字
            try:
                return str(self.persona_source.cached_name(self.role_id) or "").strip()
            except Exception:
                return ""
        except Exception:
            return ""
        return _name_from_text(str(getattr(snap, "prompt", "") or ""))

    def char_name_info(self) -> dict:
        """面板上显示参照名称是从哪来的：手动设的、人设里的、还是自动补的。"""
        try:
            override = str(self._scope.get_self("char_name_override", "") or "").strip()
        except Exception:
            override = ""
        if override:
            return {"name": override, "source": "管理员设定"}
        try:
            auto = str(self._scope.get_self("char_name_auto", "") or "").strip()
        except Exception:
            auto = ""
        current = self.char_name()
        if auto and current == auto:
            return {"name": current, "source": "自动补的（人设里没写名字）"}
        return {"name": current, "source": "跟随人设里的名字"}

    def _persona_label_cached(self) -> str:
        """只读缓存里那份人设的 label（没预热过 → 空串，不触发任何解析）。"""
        src = getattr(self, "persona_source", None)
        if src is None:
            return ""
        try:
            snap = src.cached_persona(self.role_id)
        except Exception:
            return ""
        return str(getattr(snap, "label", "") or "")

    def _forget_stale_char_name(self, label: str = "") -> None:
        """人设真的换了才作废「自动补的参照名称」。

        按人设 label 记账：label 未知（缓存还没预热、也没有现成的人设）时什么都不做，
        宁可留着旧名字，也不要每次构造都白清一次并把状态标脏。
        """
        current = str(label or self._persona_label_cached() or "")
        if not current:
            return
        try:
            if str(self._scope.get_self("char_name_auto_from", "") or "") == current:
                return
            self._scope.set_self("char_name_auto", "")
            self._scope.set_self("char_name_auto_from", current)
        except Exception:
            pass

    def forget_auto_char_name(self) -> None:
        """人设换了就把自动补的名字丢掉，下次重新从新的人设里取。"""
        try:
            self._scope.set_self("char_name_auto", "")
            self._scope.set_self("char_name_auto_from", "")
        except Exception:
            pass

    def set_char_name(self, name: str) -> str | None:
        """管理员设定参照名称。传空/「清除」= 去掉设定，回到跟随人设名。

        这是**公开入口**（面板、脚本、其它插件都能直接调），而这个名字会被拼进每一轮
        system_prompt 的引号里。`main.py` 那条指令路径已经用 `prompt_builder.sanitize_name`
        洗过一遍，这里再洗一遍：指令层洗过的不能代表所有调用方。
        清洗后为空（含代词、换行、引号、控制字符）→ **不改动现有设定**并返回 None。
        """
        raw = strip_command_words(name)
        if raw in ("", "清除", "默认", "跟随", "跟随人设", "无"):
            self._scope.set_self("char_name_override", "")
            return ""
        value = sanitize_name(raw)
        if not value:
            if self._log:
                self._log.warning(
                    f"{LOG_PREFIX} 参照名称清洗后为空（含引号/换行/代词或全是非法字符），"
                    "已忽略本次设定"
                )
            return None
        self._scope.set_self("char_name_override", value)
        return value

    @property
    def config(self) -> HumanoidConfig:
        return self._config_provider()

    def now_epoch(self) -> float:
        """整个 core 共用的 epoch 时间源：跟 `self.clock` 走。

        soma 积分、间隔事件、`last_interaction`、措辞里「过了多久」全从这里出，
        保证只有一台钟。生产里它与系统时间同一瞬；测试里换上 FrozenClock 后身体
        与场景一起冻结。钟拿不出 epoch（老测试替身）时退回系统时间，不抛错。

        顺带自查时区有没有被改过（面板上改全局城市不会经过 set_city_override），
        免得旧时区写的墙上时间被按新时区读回来，凭空来一次「新的一天」。
        """
        try:
            self._rebase_after_move()
        except Exception:
            pass
        try:
            return float(self.clock.timestamp())
        except Exception:
            return time.time()

    @property
    def scope(self) -> RoleScope:
        """服务层读写自己那份数据的唯一入口（不递 `self._scope` 那个私名）。"""
        return self._scope

    def _on_schedule_installed(self, previous, current) -> None:
        """新的一段装上后的一次性回调。

        身体只在「睡着→醒着」真的翻转时重置睡眠计时：接着睡的一段不该把这一觉
        劈成两半（昨晚睡了多久会少算）；醒着→睡着由积分自己记起点。过程跟着
        新的一段换锚点：同一件事续了就接着排阶段，换了事就现开一个新过程。
        """
        try:
            # 判定要跟日程/身体同一套（`slot_sleeps`）：模型写的睡段没有睡字，
            # 只看事件名会让「睡着→醒着」这一翻转永远不触发，睡多久也就一直不结算。
            was_sleep = slot_sleeps(previous or {})
            now_sleep = slot_sleeps(current or {})
            if was_sleep and not now_sleep:
                self.soma.note_schedule_changed()
        except Exception:
            pass
        # 日程换了一段：过程跟着换锚点（同一件事续着就接着排阶段，换了事就现开一个）。
        try:
            process = getattr(self, "process", None)
            if process is not None:
                process.note_segment_changed(current or {})
        except Exception:
            pass

    async def _persona_for_schedule(self):
        """日程生成用的当前生效人设。没接上人格源时返回 None，prompt 走中性身份。"""
        if self.persona_source is None:
            return None
        return await self.persona_source.persona(self.role_id)

    def _note_intimate_in_schedule(self, moment: float) -> None:
        """把「今天确实发生过」记到日程的私事账上（v3.1.18，B 的写侧）。

        日程这边不排这种事、也不生成它，只记一条事实：下次她自己的日程里会多一句
        「身子还软着」，但不会出现「做了什么」。记失败不影响结算。
        """
        try:
            schedule = getattr(self, "schedule", None)
            if schedule is None:
                return
            schedule.note_intimate(float(moment))
        except Exception:  # noqa: BLE001 - 记性坏了不该影响对话
            pass

    def _schedule_body(self) -> dict:
        """日程重排用的身体参考数值：每次重排现取的活值，不是静态设定。

        只给数值与周期描述，不带任何「所以该安排什么」的结论——怎么权衡是模型的事。
        """
        body: dict[str, Any] = {"now": self.clock.now().strftime("%H:%M")}
        try:
            body["energy"] = round(float(self.energy.energy), 1)
        except Exception:
            pass
        if self.config.soma_enabled:
            try:
                snap = self.soma.snapshot()
                # v3.1.17：9 个活值全给。之前只递 6 个，冷/亲近/想说话这几项
                # 在排日程时根本看不见，等于让模型猜。
                body.update(
                    {
                        "hunger": snap["hunger"],
                        "sleep_pressure": snap["sleep_pressure"],
                        "sleep_debt": snap["sleep_debt"],
                        "last_sleep_hours": snap["last_sleep_hours"],
                        "discomfort": snap["discomfort"],
                        "chill": snap["chill"],
                        "arousal": snap["arousal"],
                        "social_desire": snap["social_desire"],
                        "asleep": snap["asleep"],
                    }
                )
            except Exception:
                pass
        try:
            cycle = self.energy.cycle_description()
        except Exception:
            cycle = ""
        if cycle:
            body["cycle"] = cycle
        return body

    def _schedule_world(self) -> dict:
        """日程重排用的外界信息：今天真天气 + 节日。

        拿不到就不给——天气服务没配好时 `snapshot()` 给的是「为什么没天气」的说明书，
        那句是给主人看的，递进 prompt 会被模型当成一句天气话接着说。
        """
        world: dict[str, Any] = {}
        try:
            snap = self.weather.snapshot()
            if isinstance(snap, dict) and not snap.get("notice"):
                env = str(snap.get("env", "") or "").strip()
                if env:
                    world["weather"] = env.replace("天气：", "", 1)
        except Exception:
            pass
        try:
            holiday = self.clock.holiday()
        except Exception:
            holiday = ""
        if holiday:
            world["holiday"] = holiday
        return world

    def note_umo(self, umo: str) -> bool:
        """记下该角色最近互动的会话来源，日程靠它去解析「她是谁」。

        只在真的变了时写盘：这个字段每条消息都会被看到一次，无脑 set_self 会把
        落盘脏标记变成常驻。
        """
        text = str(umo or "").strip()
        if not text or str(self._scope.get_self("last_umo", "") or "") == text:
            return False
        self._scope.set_self("last_umo", text)
        if self.persona_source is not None:
            # 多会话部署里 umo 每条消息都可能变，而「要不要重排」只跟「人设是谁 + 今天」
            # 有关（见 `_realign_persona` 里的 stamp）。今天这份人设已经重排过就不再 spawn：
            # 否则每个群各说一句就解析一次人格（真 IO）、起一个任务，全部白跑。
            # 缓存必须**先读**——`note_umo` 一改 umo 就把人格缓存丢了（persona.py:205）。
            label = self._persona_label_cached()
            self.persona_source.note_umo(self.role_id, text)
            stamp = f"{self.clock.today_str()}:{label}" if label else ""
            if not stamp or str(self._scope.get_self("persona_realigned", "") or "") != stamp:
                self._spawn_background(self._realign_persona(), "persona-realign")
        return True

    async def _realign_persona(self):
        """今天这份日程是在还没见到人设时排的，现在认出了她是谁 → 重排一次。

        不加这一手，插件刚装好（或重启后）那天的日程会永远停在「没用人设」的版本上，
        要等到半夜跨天才能对上。每角色每人设每天最多重排一次，不会因对方换会话而反复跑。
        """
        cfg = self.config
        if not cfg.use_llm_schedule or self.persona_source is None:
            return
        try:
            persona = await self.persona_source.persona(self.role_id)
        except Exception:
            return
        if persona is None or not persona.usable:
            return
        # 真的认出人设了：如果它跟自动补名字时那份不是同一个，旧名字当场作废
        # （下一次注入从新人设正文里重取）。
        self._forget_stale_char_name(persona.label)
        today = self.clock.today_str()
        stamp = f"{today}:{persona.label}"
        if str(self._scope.get_self("persona_realigned", "") or "") == stamp:
            return
        if str(self._scope.get_self("schedule_persona", "") or "") == persona.label:
            return
        if self.schedule.source != "llm":
            # 日程现在只由“按身体现算”的兼底撑着（它只给状态、不编具体事件）。
            # 人设变了也换不出更多东西来——等模型排出的那一版接手时再重排。
            # **标记不能落**：落在前面的话，这一天都被当成「已重排」，等模型排的那版
            # 接手时反倒不重排了——正是这个函数要修的那个坑。
            return
        self._scope.set_self("persona_realigned", stamp)
        self._log.info(f"{LOG_PREFIX} 角色 {self.role_id} 认出了人设「{persona.label}」，重排今日日程")
        self.schedule.request_refresh(force=True, ignore_cooldown=True)

    def bind_persona_relation(self, persona_id: str, display_name: str = "", legacy_owners=None, legacy_relation_key: str = "", user_id: str = "") -> bool:
        return self._scope.bind_persona(persona_id, display_name, legacy_owners, legacy_relation_key, user_id)

    def persona_legacy_sources(self) -> dict[str, str]:
        """Return unmigrated role archives and their persisted last UMO, if any."""
        data = self._state_store.data or {}
        roles = data.get("roles") if isinstance(data, dict) else None
        migrated = data.get("persona_legacy_migrations") if isinstance(data, dict) else None
        if not isinstance(roles, dict):
            return {}
        migrated = migrated if isinstance(migrated, dict) else {}
        result = {}
        for role_id, role_data in roles.items():
            role_id = str(role_id)
            if role_id in migrated or not isinstance(role_data, dict):
                continue
            users = role_data.get("users")
            if not isinstance(users, dict) or not users:
                continue
            self_data = role_data.get("self")
            last_umo = self_data.get("last_umo") if isinstance(self_data, dict) else ""
            result[role_id] = str(last_umo or "").strip()
        return result

    def persona_label(self) -> str:
        """今天这份日程是按哪个人设排的（展示用，不触发解析）。"""
        stored = str(self._scope.get_self("schedule_persona", "") or "")
        if stored:
            return stored
        return self.schedule.last_persona or ""

    def _spawn_background(self, coro, name: str):
        """起一个后台任务；**已经收到停止信号就别再起**。

        卸载竞态：`stop()` 之后仍可能有人调到这里（消息路径在竞态窗口里跑完、
        后台循环在取消落地前又走了一轮）。此时 create_task 出来的协程不在 `stop()`
        的取消名单里，会一直活着并继续写 state.json。
        """
        if self._stop_event.is_set():
            # 原因码（v3.1.4）：卸载竞态里被丢掉的后台任务以前完全无声，排查「日程/循环
            # 怎么停了」时看不到任何痕迹。
            note_reason("background_after_stop", name)
            # 不 close 掉会报 "coroutine ... was never awaited"
            if asyncio.iscoroutine(coro):
                coro.close()
            return None
        try:
            task = asyncio.create_task(coro, name=f"humanoid-{self.role_id}-{name}")
        except RuntimeError:
            # 没有运行中的事件循环。同步调用路径会走到这里（测试里直接调
            # `on_message`、或停止之后残留的回调），create_task 会抛
            # "no running event loop" 把整条消息处理链炸掉——而消息本身已经
            # 处理完了，只是这次后台分析没跑。记一条原因码就够，不要抛。
            note_reason("background_no_loop", name)
            if asyncio.iscoroutine(coro):
                coro.close()
            return None
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)
        return task

    def _on_task_done(self, task: asyncio.Task) -> None:
        """任务退出时**必须**看一眼它的结局。

        原来挂的是 `self._tasks.discard`：`discard` 只把任务从集合里拿掉，谁都没读过
        `task.exception()`。于是 5 个后台循环里任何一个抛异常退出都是无声的——集合少
        一个元素，日志里一个字都没有，功能「看起来在跑」。
        """
        self._tasks.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:  # pragma: no cover - 竞态：取消落在 cancelled() 之后
            return
        if exc is not None and self._log:
            self._log.warning(
                f"{LOG_PREFIX} 角色 {self.role_id} 的后台任务 "
                f"{task.get_name()} 异常退出: {exc!r}"
            )

    def on_message(self, user_id: str, text: str, is_group: bool = False, umo: str = "",
                   is_command: bool = False, user_name: str = "") -> None:
        """一条真实用户消息的记账。

        `is_command=True` 时只推进时钟与「人在用」，**不记任何互动**：
        指令不是交谈——`/好感度` 这几个字里带着「好」，当聊天记会直接涨好感
        （实测连发 5 次 46→49.92），而且指令文本会混进情绪分析批。
        """
        now = self.now_epoch()
        self.last_activity = now
        cfg = self.config

        self.note_umo(umo)

        # 「这事到此为止」先收账，再谈情绪（3.1.15）：话头是话头，情绪是情绪，
        # 情绪层关着的时候，她挂着的那句「对方还没回应」照样得能关掉。
        # 群聊也要收——她在群里追问过的人，在群里说「解决了」同样该算数。
        if not is_command:
            try:
                self.mood.note_end_intent(user_id, text)
            except Exception:
                pass

        # 有人来找她了：给日程一个「要不要停下手上的事」的时机。
        # 只记账不重排——真正要不要重排由 refresh_due 与闸门（频率/预算/冷却）决定。
        # 只认私聊（群消息不是「有人来找她说话」），且要打破一段安静才算来访。
        # 指令不当成打断（发个 /查看日程 不是「有人来找你说话」）。
        if not is_command:
            try:
                # 把正文一起递下去：私聊里那句「在吗/你在干嘛/陪我」是「明确叫住她」，
                # 可以不必熬过安静间隔就算一次来访（`schedule_interrupt_on_call`）。
                # 不传 text 时 service 的行为与以前完全一致，所以这是一个纯增量参数。
                self.schedule.note_interruption(is_group=is_group, text=text)
            except Exception:
                pass
            # 别人刚说的话够重，让日程也有机会因此停下或改主意。
            # 极性不在这里判：mood 层已经有本地词典 + 模型融合的结论（账本），
            # 重复判一遍就会出现「两个情绪层各说各话」。这里只把那一笔的
            # 性质（kind）转交给日程，措辞由日程层按天抽签。
            try:
                self._note_schedule_event(user_id, text, is_group=is_group, now=now)
            except Exception:
                pass

        # 亲密「到底发生过没有」：独立于 ccb 状态机（门槛 78 好感多数人够不着，
        # 线上 9136 个用户条目里 ccb_done_count 全是 0）。只看正文，命中就记一次。
        #
        # **群里不记**（P0-1）：`ccb.evaluate` 的 `is_group` 是硬闸，可这条记录层
        # 原来没有同一条闸——群里一句「你做了什么」照样 +1 次、照样结算好感/亲近欲/
        # 攻击性。状态机说"这里绝不可能发生"，账上却在加，规矩自己破了。
        # `readable()` 与 main.py 的同款判断一致：情绪层关着时她根本没有"这段关系"。
        if not is_command and not is_group and self._ccb_gate_ok(user_id):
            try:
                # (P3）：安全闸已收进 `_ccb_gate_ok`。低龄 / 血缘人设**连账都不记**——
                # 状态机那边已经拦了，这边不同口径的话，账上会留下"发生过 N 次"
                # 而场景一次都没出过，比不拦更糟。
                if _ccb.detect_occurrence(text):
                    _us = self._scope.user_state(user_id)
                    # v3.0.0（审核 P2-22 / B 的实现）：纯聊天文本命中必须在真实场景
                    # 内才入账。以前任何私聊一句「我们亲密了」就能 +1 并写档案，
                    # 绕过 38/50 门槛、场景分与冷却；社交层又拿 ccb_done_count 判断
                    # 「是否发生过」。场景外直接返回 False，下面结算不会执行。
                    if _ccb.note_occurrence_in_scene(_us, now):
                        self._note_intimate_in_schedule(now)
                        # 结算：明确拒绝 → 掉好感；到基线且不是第一次 → 多涨并降攻击。
                        # P1：拒绝有两个来源——**他**这条消息在拒绝（他不想），
                        # 或者**她**刚刚明确说过不要（她不想要）却仍然发生了。
                        # 后者才是真正该扣好感的那种，所以两处都要看。
                        _prof = self.mood.profile(user_id) or {}
                        _eff = _ccb.occurrence_effects(
                            _us, _prof,
                            refused=_ccb.detect_refusal(text)
                            or _ccb.refused_within(_us, now),
                        )
                        # 只走已有的公开 setter：好感一个、其余三个直接写档案。
                        if "affection" in _eff:
                            self.mood.set_affection(user_id, _eff["affection"])
                        for _k in ("libido", "aggression"):
                            if _k in _eff:
                                _prof[_k] = _eff[_k]
                        if _eff:
                            self.mood.mark_dirty() if hasattr(self.mood, "mark_dirty") else None
            except Exception:
                pass

        # (B + D）：场景内的姿势/位置感知与强制收场。
        # 只在私聊——群里没有场景（`evaluate` 的 is_group 是硬闸）。
        if not is_command and not is_group and self._ccb_gate_ok(user_id):
            self._ccb_consent_user_turn(user_id, text, now)
            self._ccb_end_if_stale(user_id, now)
            self._ccb_note_intimacy(user_id, text, now)
            self._ccb_note_scene_text(user_id, text, now, source="user")
            # 场内推进（源自 fish_heart）：必须排在 ccb 那一串之后——它读的是
            # 同一轮 consent / activity_at 刚写好的结果。反过来（先推进再判同意）
            # 会让刚被拒绝的那一轮还推进一次，用户看到的就是「说了不要还在继续」。
            self._intimate_advance(user_id, text, now)

        # 先把身体推进到「现在」，再记账：否则本轮用的是上一轮的困意与饥饿。
        if cfg.soma_enabled:
            # 在推进之前看「她此刻是不是在睡」：消息不掀被子（睡着的那一段不重掷），
            # 但要留一个「被吵到」的痕迹，醒来时睡眠惯性会更长（C2）。
            # 指令不算：发个 /查看日程 不是有人来找她说话。
            if not is_command:
                try:
                    if self.soma.wake_state().get("asleep"):
                        self.soma.note_disturbed(now)
                except Exception:
                    pass
            self.soma.advance(now)
        self.energy.advance_cycle()

        # 时间间隔属于“事件”，必须先读取旧状态，再写入当前时间。
        # 新用户回合开始，上一回合的“回来事件”到此结束，避免后续消息反复追问同一件事。
        # 指令不参与：发个 /查看日程 不该重置「TA多久没说话了」，也不该产生“回来”事件。
        if not is_command:
            self.behavior.clear_user_events(user_id)

            last_ts = self._scope.get_user(user_id, "last_interaction")
            previous_message = self._scope.get_user(user_id, "last_message")
            event = self.behavior.process_interval(
                user_id=user_id,
                now=now,
                last_ts=last_ts,
                last_message=previous_message,
            )
            if event is not None:
                self.behavior.add_event(user_id, event)

            # 当前消息成为下一次“回来时”可参考的上一条消息。
            # v3.0.0（联动 P2-3）：`last_interaction` 保持旧语义 = **TA 上次说话**
            #（社交层一直按这个读，只加不改）；`peer_said_at` 是同一时刻的显式别名。
            # 她说话不再推进这里的值，而是记 `her_said_at`（见 _note_social_outgoing）。
            self._scope.set_user(user_id, "last_interaction", now)
            self._scope.set_user(user_id, "peer_said_at", now)
            # 联动 P2-5：social 的两条兜底分支读 user 级 name / base_affection，
            # 这里只**加**一份副本，不改既有 nickname/display_name/mood.base_affection。
            self._mirror_social_fallback_fields(user_id, user_name)
            if text:
                self._scope.set_user(user_id, "last_message", {
                    "text": text[:120],
                    "timestamp": now,
                })
                # 记住 TA 说过什么：注入里一句「TA之前说过『我猫今天吐了』」就能让她像个
                # 一直在听的人，而不是每条都重新认识你。本地采样，零额外调用。
                if self._mood_tracks(user_id, is_group):
                    self.mood.note_said(user_id, text, now)
                # v4.3.16：关系画像与情绪动力学（本地信号判定，不额外调模型）。
                try:
                    relationships.note_message(self._scope, user_id, text, now)
                except Exception:
                    pass

        self.energy.advance()
        # 群消息不计入体力消耗（v3.1.12）：她在一个群里潜水、听别人聊天，不等于
        # 她在陪人说话——下面第 1068 行 `soma.note_chat` 早就是这个判据（注释：
        # 「群聊里潜水不等于被陪」），体力/社交能量却没跟着走。
        # 后果是实测出来的：71 个群的背景流量一天就能把她扣到 0，于是真正需要她
        # 开口的私聊被社交层的 20 分硬闸（`gate_energy_floor`）先挡掉，4 个角色里
        # 3 个「饿死」。体力该反映**她自己的活动量**，不是群里别人说话的总量。
        if not is_command and not is_group:
            self.energy.consume_for_message()

        # 聊天频率感靠这个计数：TA今天话不少/很少，中间档不给。指令不该算「话」。
        if not is_command:
            today = self.clock.today_str()
            if str(self._scope.get_self("daily_msg_date", "") or "") != today:
                self._scope.update_self(daily_msg_date=today, daily_msg_count=1)
            else:
                try:
                    count = int(self._scope.get_self("daily_msg_count", 0) or 0)
                except (TypeError, ValueError):
                    count = 0
                self._scope.set_self("daily_msg_count", count + 1)

        if cfg.soma_enabled and not is_command:
            # 群聊的唤醒增益单独算（3.1.15）：同一条消息会被群里每一个角色各记一次，
            # 71 个群一天几万条下来，四个角色的 arousal 全部顶死在 100 —— 身体状态
            # 失去区分度，注入里永远写「很兴奋」。群里潜水本来也不该跟私聊一样被撩起来。
            self.soma.note_message(is_group=is_group)

        if cfg.social_energy_enabled and not is_command and not is_group:
            # 同上：社交能量是「她还剩多少耐心陪人聊」，不是「群里今天有多少条」。
            self.social.consume_for_message()

        # 衰减只对**已有档案**的人做。decay_user 以前无条件执行，而它内部第一步是
        # `user_state()`（读就建条目），于是群里每条消息、每条指令都给发言者留一条
        # 永久条目——读一眼就建档，和注入侧「群里不给陌生人建档」相反（审核 F2）。
        # 情绪层关掉时也不该有档案可衰减。
        if cfg.mood_enabled and self._scope.peek_user(user_id, "mood", None) is not None:
            self.mood.decay_user(user_id)
        if cfg.soma_enabled and not is_group and not is_command:
            # 私聊算「有人陪」，把想说话的程度泄掉；群聊里潜水不等于被陪。
            # 指令不算陪伴。
            self.soma.note_chat(now)
        if not is_command:
            self._dispatch_async(user_id, text, is_group=is_group, umo=umo)

    # ─── 社交层兜底字段（v3.0.0，联动 P2-5）──────────────────

    def _mirror_social_fallback_fields(self, user_id: str, sender_name: str = "") -> None:
        """把社交层兜底要用的两个 **user 级**键补一份：`name` 与 `base_affection`。

        social/core_bridge.py 的称呼三级回退第三级读 `user.name`、好感基线在
        `mood.base_affection` 拿不到时读 `user.base_affection`；而 Core 一直只写
        `display_name` 与 mood 子字典，这两条兜底分支**永远不产出**（联动 P2-5）。

        只加不改：

        * 既有 `nickname` / `display_name` / `mood.base_affection` 的语义与优先级
          完全不动；这里只是同一份事实的 user 级副本；
        * 值没变就不写（避免每条消息多一次 mark_dirty 与写盘放大）；
        * 没有 mood 档案的用户不补 base_affection（不为陌生人建档）；
        * 任何异常都吞掉——这是参考字段，坏掉不该影响一条消息的记账。
        """
        uid = str(user_id or "").strip()
        if not uid:
            return
        scope = self._scope
        cleaned = ""
        if sender_name:
            try:
                from .services.mood import clean_display_name

                cleaned = clean_display_name(str(sender_name), uid)
            except Exception:
                cleaned = ""
        if cleaned:
            try:
                if cleaned != str(scope.peek_user(uid, "name", "") or ""):
                    scope.set_user(uid, "name", cleaned)
            except Exception:
                pass
        try:
            record = scope.peek_user(uid, "mood")
            if not isinstance(record, dict):
                return
            raw = record.get("base_affection")
            if raw is None:
                return
            base = float(raw)
            if base != base:  # NaN
                return
            current = scope.peek_user(uid, "base_affection")
            try:
                unchanged = current is not None and abs(float(current) - base) <= 1e-6
            except (TypeError, ValueError):
                unchanged = False
            if not unchanged:
                scope.set_user(uid, "base_affection", round(base, 2))
        except (TypeError, ValueError):
            return
        except Exception:
            return

    def _note_schedule_event(
        self, user_id: str, text: str, *, is_group: bool = False, now: float = 0.0
    ) -> bool:
        """别人刚说的话够重，让日程也有机会因此停下或改主意。

        极性**不在这里判**。mood 层已经有本地词典 + 模型融合的结论，而且它把
        每一笔的**性质**（kind：很上心 / 温和 / 有点冷 / 很敷衍 / 一直没被理）
        写进了账本。在这里重复判一遍，就会出现「两个情绪层各说各话」——
        插件说她被夸了，日程说她被骂了。

        所以这里只做两件事：用同一个 `local_delta` 看这句话有多重，
        再把这一笔的性质转交给日程。措辞由日程层按（角色, 事件, 日期）抽签，
        同一天不会把同一句话说两遍。

        群消息也记：群里发生的事她一样该知道。真正的闸在日程层（保鲜期 + 冷却），
        被连骂三句只算一件事，一句话不会让她一整天都在重排。
        """
        body = str(text or "").strip()
        if not body:
            return False
        # 情绪层没开时日程也不该凭空知道她被骂了——同一个开关，同一个口径。
        # 群聊口径与情绪层保持一致（3.1.15）：只跟已经有档案的熟人。
        if not self._mood_tracks(user_id, is_group):
            return False

        try:
            from .services.mood import _event_kind, local_delta
        except Exception:
            return False

        try:
            delta = local_delta(body)
        except Exception:
            return False
        weight = float(getattr(delta, "affection", 0.0) or 0.0)
        # 中性的话（问句、陈述、客套）不进日程：不然每句话都值得重排一次，
        # 多用户部署里她整天在改主意，反而没有日子了。
        if abs(weight) < 1e-3:
            return False

        kind = _event_kind(weight)
        if not kind:
            return False

        try:
            return bool(
                self.schedule.note_event(
                    kind=kind,
                    seed=[self.role_id, user_id],
                    is_group=is_group,
                    now=now or self.now_epoch(),
                )
            )
        except Exception:
            return False

    def _mood_tracks(self, user_id: str, is_group: bool) -> bool:
        """这条消息该不该进情绪层。

        `mood_enabled_in_group=False` 的本意是**不给群里的人建档**（旧实现里
        `decay_user` 的 `user_state()` 读一眼就建条目，71 个群的背景流量能凭空
        攒出几千份空壳档案）。但它顺手把「群里的话她也听得见」一起关掉了：
        实测 29 小时窗口里群聊情绪分析 0 次、私聊 77 次，而群消息占全部入站
        消息的九成以上——她在群里被骂一整天情绪不动，回到私聊才一次性补上。

        现在把两件事拆开：群里照常跟踪，但**只跟已经有档案的人**（私聊聊过的
        熟人）。陌生人照样不建档，所以状态文件不会重新长回来。
        """
        if not self.config.mood_enabled:
            return False
        if not is_group:
            return True
        if self.config.mood_enabled_in_group:
            return True
        try:
            return bool(self.mood.has_profile(user_id))
        except Exception:
            return False

    def _dispatch_async(
        self, user_id: str, text: str, is_group: bool = False, umo: str = ""
    ):
        if self._mood_tracks(user_id, is_group):
            self._spawn_background(
                self.mood.update_from_message_async(
                    user_id, text, umo=umo, is_group=is_group
                ),
                "mood-update"
            )
        # 用 should_refresh() 而不是 is_stale()：这一行是**每条消息**都会走的，
        # 只看 is_stale() 的话，「取不到天气」会变成「每条消息一次 HTTP 请求」。
        if self.weather.should_refresh():
            self._spawn_background(self.weather.refresh_async(), "weather-refresh")

    def build_injection(
        self,
        user_id: str,
        is_group: bool = False,
        text: str = "",
        user_name: str = "",
        char_name: str = "",
        memory_text: str = "",
    ) -> str:
        """拼本次请求要追加的事实块。

        **不记互动**：时间间隔、情绪都在 `on_message` 里记过账，这里再记一次就会把
        「上一次说话」推到当前这一条上，间隔永远算不出来。
        但它并不是纯粹只读——`soma.advance()` 会把身体推进到此刻（身体本来就该随时间
        自己走），注意力的在意度也可能回写（只限**已有**记录的用户，见 `behavior.care`）。

        `memory_text` 由调用方（`main.inject_context`，异步）从记忆插件取好后传进来：
        这里是同步的，不能在热路径上 await。空串表示没装记忆插件或这次没取到，
        事实块照常拼，只是少那一句。
        """
        now = self.now_epoch()
        if self.config.soma_enabled:
            self.soma.advance(now)
        events = self.behavior.consume_relevant_events(user_id, now)
        # compute_agency 的基线来自 social_energy / energy，跟有没有事件无关；events 只是
        # 往上叠增量。原来包了一层 `if events:`，于是她一天里绝大多数时候算出来的 agency
        # 都是空的——而那恰恰是最该给模型的参考：精力足、社交意愿高的时候，模型不会知道
        # 「她现在其实挺想说点什么」，只能自己从身体读数猜。
        try:
            agency = self.behavior.compute_agency(
                events=events,
                social_energy=self.social.value,
                energy=self.energy.energy,
            )
        except Exception:
            agency = {}
        # 注意力三轴：上心程度要看 TA 这句活本身，所以得把原文递进去。
        try:
            interest = self.behavior.interest_state(user_id, now, text=text, is_group=is_group)
        except Exception:
            interest = {}
        # 人设不进这里：以前会摘「说话方式」的原句传下去，结果人设里写给作者看的示例
        # 对话原样进了每一轮聊天。AstrBot 已经把人设放进 system_prompt，不需要再搬一遍。
        result = self.prompt_builder.build(
            user_id, is_group, events=events, agency=agency, text=text,
            interest=interest,
            char_name=char_name or self.char_name(),
            user_name=user_name,
            memory_text=memory_text,
        )
        # v4.3.16：只注入采用过的关系理解；没有资料/记忆/明显情绪偏移时返回空串。
        try:
            rel_block = relationships.prompt_block(self._scope, user_id, now)
        except Exception:
            rel_block = ""
        return (rel_block + "\n" + result) if (rel_block and result) else (rel_block or result)

    # -------------------- 叙事心理层（psyche）--------------------

    def _psyche_body_modulation(self) -> float:
        """把身体状态折成一个 -1..1 的调制数：清醒有精力=正，困/累=负。

        这是「身体—心理缝合」的接缝：psyche 本体不读 body 数值，只认这个数。
        """
        try:
            snap = self.soma.snapshot() or {}
            asleep = float(snap.get("asleep", 0.0) or 0.0) >= 1.0
            if asleep:
                return -1.0
            sleep_pressure = float(snap.get("sleep_pressure", 0.0) or 0.0)
            energy = float(getattr(self.energy, "energy", 50.0) or 50.0)
            # 困意越高越不想纠结，精力越低越懒得想；刚睡醒（低困意）为正。
            val = (energy - 50.0) / 50.0 - sleep_pressure / 100.0
            return max(-1.0, min(1.0, val))
        except Exception:
            return 0.0

    def psyche_injection(self, user_id: str, *, text: str = "") -> str:
        """本轮该递给模型的心理轻提示（她惦记的事 / 看错的人）。

        文字全是她自己之前生成的，这里只做「哪件够格浮上来」的确定性筛选。
        没有够格的事就返回空串——安静是常态。
        """
        store = getattr(self, "psyche_store", None)
        if store is None:
            return ""
        try:
            now = self.now_epoch()
            st = store.state(user_id)
            st.decay(now)
            lines = st.injection_lines(
                local_hour=int(self.clock.now().hour),
                text=text,
                body_modulation=self._psyche_body_modulation(),
                now=now,
            )
            if not lines:
                return ""
            # 记下这轮反刍到的心事（抑制连着念叨 + 回涨显著性）
            for c in st.ruminating(
                local_hour=int(self.clock.now().hour), text=text,
                body_modulation=self._psyche_body_modulation(), now=now,
            ):
                st.note_echo(c.key, now=now)
            store.save_state()
            # 心理文字本就是模型生成的第一人称，不再做人称转换（转了反而会改坏引号里的话）
            body = "；".join(dict.fromkeys(lines))  # 保序去重
            return "\n\n" + _psyche.INJECTION_MARK + "\n" + body + "。"
        except Exception as exc:
            self._log.debug(f"{LOG_PREFIX} 心理注入失败，本轮跳过: {exc}")
            return ""

    def psyche_urge(self, user_id: str, *, text: str = "") -> str:
        """v3.1.47：她自己憋着想说的那句（压强过阈值才给，原文来自她自己）。

        与 `psyche_injection` 分开成块：相关系数是「她想主动开口的动机」，不该跟
        身体/日程背景句一起被照抄闸当成念稿删掉；出站闸按 URGE_MARK 放行。
        """
        store = getattr(self, "psyche_store", None)
        if store is None:
            return ""
        try:
            now = self.now_epoch()
            st = store.state(user_id)
            st.decay(now)
            hour = int(self.clock.now().hour)
            urge = st.urge_to_speak(
                local_hour=hour, text=text,
                body_modulation=self._psyche_body_modulation(), now=now,
            )
            return "" if not urge else "\n\n" + _psyche.URGE_MARK + "\n" + urge + "。"
        except Exception as exc:
            self._log.debug(f"{LOG_PREFIX} 主动动机生成失败，本轮跳过: {exc}")
            return ""

    def psyche_proactive_pressure(self, user_id: str) -> float:
        """给自主社交层读的主动压强（0..1）。拿不到就 0。"""
        store = getattr(self, "psyche_store", None)
        if store is None:
            return 0.0
        try:
            return store.state(user_id).proactive_pressure(
                local_hour=int(self.clock.now().hour), now=self.now_epoch()
            )
        except Exception:
            return 0.0

    def psyche_panel(self, user_id: str) -> str:
        """给她看的可观测面板：惦记什么、缺什么、怎么看他、反刍到哪一步。"""
        store = getattr(self, "psyche_store", None)
        if store is None:
            return "心理层未启用。"
        try:
            st = store.state(user_id)
            st.decay(self.now_epoch())
            lines = [f"〔她心里的账 · {self.char_name() or self.role_id}视角〕"]
            _n = len(st.active_concerns())
            _need, _val = st.top_need()
            from .psyche import NEED_LABELS as _NL
            lines.append("　" + (
                f"她心里装着 {_n} 件事，最想要的是{_NL.get(_need, _need)}。"
                if _n else "她这会儿心里挺安静，没惦记什么。"
            ))
            concerns = st.active_concerns()
            if concerns:
                lines.append("惦记的事：")
                rum_keys = {c.key for c in st.ruminating(
                    local_hour=int(self.clock.now().hour), now=self.now_epoch())}
                for c in concerns[:5]:
                    tag = "（此刻正想起）" if c.key in rum_keys else ""
                    lines.append(f"- {c.text}（显著性 {c.significance:.2f}）{tag}")
            else:
                lines.append("惦记的事：暂时没有——她现在心里是安静的。")
            need, val = st.top_need()
            from .psyche import NEED_LABELS
            lines.append(f"最缺的：{NEED_LABELS.get(need, need)}（欠 {val:.2f}）")
            if st.view.traits:
                lines.append("我眼里的你：" + "、".join(st.view.traits))
            if st.view.misread:
                lines.append("可能在看错：" + st.view.misread)
            recent = [e for e in store.journal
                      if e.kind == "self" and e.role_id == self.role_id
                      and e.user_id == str(user_id)][-3:]
            if recent:
                lines.append("最近写下的：")
                for e in recent:
                    lines.append(f"- {e.text}")
            pressure = st.proactive_pressure(
                local_hour=int(self.clock.now().hour), now=self.now_epoch())
            lines.append(f"主动压强：{pressure:.2f}")
            return "\n".join(lines)
        except Exception as exc:
            return f"心理面板读取失败：{exc}"

    # -------------------- 个人主体层（自我认知 / 目标 / 经历）--------------------
    # 为什么面板与注入都从这里出：SelfModel 是角色级的（换谁跟她聊她都是她），
    # 所以注入只挑「稳定」条目、按相关性挑一条；候选只进 /拟人 自我 面板。

    def _self_model_on(self) -> bool:
        try:
            return bool(getattr(self.config, "self_model_enabled", True))
        except Exception:
            return True

    def _reflect_experience_cards(self, *, limit: int = 8, kinds=None) -> list:
        """给 SelfWriter 的近期经历（只给真的发生过的几类，防把生成当真实）。"""
        store = getattr(self, "experience_store", None)
        if store is None:
            return []
        try:
            # 只读层 A（public_only）：角色级反思不能读私人对话。以前是
            # `include_private=True` 且不传 who，模型能看到所有人的私事，
            # 写出的 statement 却注入给所有人（v4.3.0，报告 P0）。
            rows = store.read(limit=limit, kinds=kinds, public_only=True)
        except Exception:
            return []
        out = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            out.append(
                {
                    "id": str(row.get("id", "") or ""),
                    "kind": str(row.get("kind", "") or ""),
                    "what": str(row.get("what", "") or ""),
                    "when_text": str(row.get("when_text", "") or ""),
                }
            )
        return out

    def _reflect_goal_cards(self) -> list:
        store = getattr(self, "goals_store", None)
        if store is None:
            return []
        try:
            book = store.book()
            goals = book.open_goals()[:8]
        except Exception:
            return []
        return [
            {
                "title": g.title,
                "status": g.status,
                "progress": round(float(g.progress), 2),
                "next_step": g.next_step,
                "obstacles": list(g.obstacles)[:3],
            }
            for g in goals
        ]

    def _decision_sink(self, *, kind: str, context: str, chosen: str, options=None,
                       reason: str = "", expected: str = "", now=None) -> bool:
        """SelfWriter 反思产出的决策落成条目（只收会改变走向的那几类）。"""
        store = getattr(self, "decision_store", None)
        if store is None:
            return False
        picked = list(options) if isinstance(options, (list, tuple)) else []
        item = store.add(
            kind, context, chosen,
            options=picked, reason=reason, expected=expected, now=now,
        )
        if item is not None:
            # 她自己做的选择也进层 A（角色级、无 who）：这是「她自己的生活」
            # 里最硬的一种材料——决定是她下的，理由是她给的。
            exp = getattr(self, "experience_store", None)
            if exp is not None:
                try:
                    what = "她决定：" + str(chosen or "")[:80]
                    if reason:
                        what += "（因为" + str(reason)[:40] + "）"
                    exp.add(
                        _experience.KIND_CHANGE,
                        what,
                        who="",
                        source=_experience.SRC_DECISION,
                        private=False,
                        now=now,
                    )
                except Exception as exc:
                    if self._log:
                        self._log.debug(f"{LOG_PREFIX} 决策进层 A 失败: {exc}")
        return item is not None

    def decisions_panel(self, *, limit: int = 10) -> str:
        """`/拟人 决策`：她做过的选择、当时的理由与后来的实情。"""
        store = getattr(self, "decision_store", None)
        if store is None:
            return "个人主体层未启用。"
        try:
            lines = store.panel_lines(limit=limit)
            if not lines:
                return (
                    "她还没有自己做过需要记账的选择——这类记录只从"
                    "「改计划 / 开始或放下目标 / 主动联系 / 独处·出门·休息」长出来。"
                )
            return "\n".join(lines)
        except Exception as exc:
            return f"决策面板读取失败：{exc}"

    def self_consent(
        self,
        user_id: str,
        *,
        affection: Optional[float] = None,
        base_affection: Optional[float] = None,
        libido: Optional[float] = None,
        base_libido: Optional[float] = None,
        arousal: Optional[float] = None,
    ):
        """她这一侧对当前这个人的意愿/边界/余韵（None = 没启用，调用方走旧门槛）。"""
        store = getattr(self, "self_store", None)
        if store is None:
            return None

        def _num(value, default):
            try:
                out = float(value)
            except (TypeError, ValueError):
                return default
            if out != out:  # NaN
                return default
            return out

        try:
            if not bool(getattr(self.config, "ccb_use_self_model", True)):
                return None
            prof = {}
            try:
                prof = self.scope.peek_user(user_id, "mood", {}) or {}
            except Exception:
                prof = {}
            aff = _num(affection, _num(prof.get("affection"), 46.0))
            lib = _num(libido, _num(prof.get("libido"), 34.0))
            base_lib = _num(base_libido, _num(prof.get("base_libido"), lib))
            ar = 50.0 if arousal is None else _num(arousal, 50.0)
            floor = _num(getattr(self.config, "ccb_self_model_floor", 0.30), 0.30)
            model = store.model()
            return model.private_life.allows(
                str(user_id or ""),
                libido=lib,
                base_libido=base_lib,
                arousal=ar,
                affection=aff,
                floor=floor,
                now=self.now_epoch(),
            )
        except Exception as exc:
            self._log.debug(f"{LOG_PREFIX} 她那一侧的判断取不到，本轮走旧门槛: {exc}")
            return None

    def self_model_block(self, user_id: str, *, text: str = "") -> str:
        """本轮递给模型的「她自己的底子」（稳定认知 1 行 + 目标 1 行，带冷却）。

        候选条目**不进这里**：没经过证据的自我描述进上下文，等于让模型替她定人格。
        """
        store = getattr(self, "self_store", None)
        if store is None or not self._self_model_on():
            return ""
        try:
            max_self = int(getattr(self.config, "self_inject_self_lines", 1) or 0)
            max_goal = int(getattr(self.config, "self_inject_goal_lines", 1) or 0)
            if max_self <= 0 and max_goal <= 0:
                return ""
            model = store.model()
            goals = None
            gstore = getattr(self, "goals_store", None)
            if gstore is not None and max_goal > 0:
                try:
                    goals = gstore.book()
                except Exception:
                    goals = None
            block = _self_model.render_block(
                model,
                goals=goals,
                text=text,
                max_self=max(0, max_self),
                max_goal=max(0, max_goal),
                now=self.now_epoch(),
            )
            if block:
                # 冷却时间戳要落盘，否则重启后同一句会立刻再说一遍。
                store.save(model)
            return block
        except Exception as exc:
            self._log.debug(f"{LOG_PREFIX} 自我认知注入失败，本轮跳过: {exc}")
            return ""

    def prompt_blocks(self, user_id: str, *, text: str = "") -> str:
        """本轮递给模型的三个固定上下文段（她眼里的自己 / 正在推进的事 / 最近经历的）。

        与 `self_model_block` 是**替代**关系而不是并列：两者说的都是「她认下的认知」和
        「她的活跃目标」，同时注入就会在同一条消息里说两遍（一遍第三人称带抬头、一遍
        第一人称）。所以 main.py 里二选一：默认走这里，开关关掉才回到 `self_model_block`。

        失败安全：任何一段取不到数据就整段不输出；这里再兜一层 try/except，
        「拼 prompt」这条路不许冒异常（三段都是锦上添花，坏了不该影响这轮回复）。
        """
        if not bool(getattr(self.config, "prompt_blocks_enabled", True)):
            return ""
        try:
            return _prompt_blocks.render_blocks(self, user_id, text=text)
        except Exception as exc:
            self._log.debug(f"{LOG_PREFIX} 固定上下文段拼装失败，本轮跳过: {exc}")
            return ""

    def self_panel(self) -> str:
        """`/拟人 自我`：她对自己的认知（稳定 / 候选 / 矛盾）+ 私生活那一层。"""
        store = getattr(self, "self_store", None)
        if store is None:
            return "个人主体层未启用（配置里 self_model_enabled 关着，或初始化失败）。"
        try:
            now = self.now_epoch()
            model = store.model()
            lines = [f"〔她的自我档案 · {self.char_name() or self.role_id}〕"]
            stable = model.stable()
            cands = model.candidates()
            disputed = model.disputed()
            if not (stable or cands or disputed):
                lines.append("还没有形成任何对自己的认知——多聊几天，她才会慢慢知道自己是什么样的人。")
            if stable:
                lines.append("她认下的（会作为背景进入上下文，不是台词）：")
                for e in stable[:12]:
                    lines.append(
                        "- " + e.id[:6] + " [" + e.kind + "] " + e.statement
                        + "（证据 " + str(len(e.evidence)) + " 条，置信 "
                        + "{:.2f}".format(float(e.confidence)) + "）"
                    )
            if cands:
                lines.append("还在观望的候选（只在这里，不进上下文）：")
                for e in cands[:12]:
                    lines.append(
                        "- " + e.id[:6] + " [" + e.kind + "] " + e.statement
                        + "（证据 " + str(len(e.evidence)) + " 条，置信 "
                        + "{:.2f}".format(float(e.confidence)) + "）"
                    )
            if disputed:
                lines.append("她自己也拿不准的（有反证，暂时不作数）：")
                for e in disputed[:8]:
                    lines.append("- " + e.id[:6] + " [" + e.kind + "] " + e.statement)
            lines.extend(model.private_life.panel_lines(now=now))
            lines.append("改一条：/拟人 修正 <编号> <新的说法>；不要了：/拟人 撤销 <编号>")
            return "\n".join(lines)
        except Exception as exc:
            return f"自我档案读取失败：{exc}"

    def goals_panel(self) -> str:
        """`/拟人 目标`：她想做的事（进行中 / 挂起 / 已收尾），以及改与停的入口。"""
        store = getattr(self, "goals_store", None)
        if store is None:
            return "个人主体层未启用。"
        try:
            book = store.book()
            lines = [f"〔她想做的事 · {self.char_name() or self.role_id}〕"]
            active = book.active()
            paused = book.paused()
            if not active and not paused:
                lines.append("她还没有自己的目标——它不会凭空出现，等聊天里聊出真的想做的事。")
            for g in active:
                lines.append(
                    "- " + g.id[:6] + " " + g.title
                    + "（进度 " + str(int(float(g.progress) * 100)) + "%）"
                )
                if g.cause:
                    lines.append("  起因：" + str(g.cause))
                if g.obstacles:
                    lines.append("  卡在：" + "、".join(str(x) for x in g.obstacles[:3]))
                if g.next_step:
                    lines.append("  下一步：" + str(g.next_step))
            if paused:
                lines.append("挂起的：")
                for g in paused:
                    lines.append("- " + g.id[:6] + " " + g.title + "（暂停中）")
            done = [g for g in book.goals.values() if g.status in ("done", "abandoned")]
            if done:
                lines.append("已经收尾的：" + str(len(done)) + " 个（记录留着，不删）")
            lines.append("改进度：/拟人 目标改 <编号> <0-100>；暂停：/拟人 目标停 <编号>；恢复：/拟人 目标续 <编号>")
            return "\n".join(lines)
        except Exception as exc:
            return f"目标面板读取失败：{exc}"

    def experience_panel(self, *, limit: int = 14, who: str = "") -> str:
        """`/拟人 经历`：她记着真发生过的事（区分真的发生 / 只是打算 / 生成设定）。"""
        store = getattr(self, "experience_store", None)
        if store is None:
            return "个人主体层未启用。"
        try:
            lines = [f"〔她记着的事 · {self.char_name() or self.role_id}〕"]
            rows = store.panel_lines(limit=limit, who=who or None)
            if not rows:
                lines.append("还是空白——经历只从真的聊天里长出来，日程和生成内容不会被当成经历过。")
            else:
                lines.extend(rows)
            lines.append("（写着「只是打算 / 生成设定」的，不会被当成真的发生过）")
            return "\n".join(lines)
        except Exception as exc:
            return f"经历面板读取失败：{exc}"

    def _find_self_entry(self, prefix: str):
        store = getattr(self, "self_store", None)
        if store is None:
            return None, None
        key = str(prefix or "").strip().lower()
        if not key:
            return None, None
        model = store.model()
        for entry in model.entries.values():
            if str(entry.id).lower().startswith(key):
                return model, entry
        return model, None

    def self_correct(self, prefix: str, statement: str) -> str:
        """人工修正一条自我认知（改完回到候选，重新攒证据）。"""
        store = getattr(self, "self_store", None)
        if store is None:
            return "个人主体层未启用。"
        model, entry = self._find_self_entry(prefix)
        if entry is None:
            return "没找到编号 " + str(prefix) + " 的那条——/拟人 自我 里能看到编号。"
        try:
            model.correct(entry.id, str(statement or ""))
            store.save()
            return "已改成：" + str(statement) + "（回到候选，等新的证据再算数）"
        except Exception as exc:
            return f"修正失败：{exc}"

    def self_retire(self, prefix: str) -> str:
        """人工撤销一条自我认知（不再注入、不再算数，记录保留）。"""
        store = getattr(self, "self_store", None)
        if store is None:
            return "个人主体层未启用。"
        model, entry = self._find_self_entry(prefix)
        if entry is None:
            return "没找到编号 " + str(prefix) + " 的那条。"
        try:
            model.retire(entry.id)
            store.save()
            return "已撤销：" + entry.statement
        except Exception as exc:
            return f"撤销失败：{exc}"

    def goal_update(self, prefix: str, *, progress=None, status: str = "") -> str:
        """人工改目标：进度 / 暂停 / 恢复。变更都留历史。"""
        store = getattr(self, "goals_store", None)
        if store is None:
            return "个人主体层未启用。"
        try:
            book = store.book()
            key = str(prefix or "").strip().lower()
            goal = None
            for item in book.goals.values():
                if str(item.id).lower().startswith(key):
                    goal = item
                    break
            if goal is None:
                return "没找到编号 " + str(prefix) + " 的目标。"
            if progress is not None:
                book.update(goal.id, progress=float(progress) / 100.0)
                store.save(book)
                return "「" + goal.title + "」进度改成 " + str(int(float(progress))) + "%"
            if status:
                book.set_status(goal.id, status, note="人工调整")
                store.save()
                return "「" + goal.title + "」已改成 " + str(status)
            return "没说改什么。"
        except Exception as exc:
            return f"目标修改失败：{exc}"

    def self_note_turn(self, user_id: str, *, user_text: str, her_reply: str) -> None:
        """一轮聊完之后：记一条经历（真的发生过），并按节流派一次反思。

        经历只在这一轮有实质内容时才写：每句「嗯」「哈哈」都进流水的话，
        反思读到的就是一堆噪声，认知反而更不准。
        """
        if not self._self_model_on():
            return
        store = getattr(self, "experience_store", None)
        if store is not None:
            try:
                said = (user_text or "").strip()
                reply = (her_reply or "").strip()
                if len(said) >= 12 or len(reply) >= 40:
                    # 层 B：这一轮的原话，只服务这个人。
                    store.add(
                        _experience.KIND_ACTUAL,
                        "他：" + said[:60] + "／她：" + reply[:80],
                        who=str(user_id or ""),
                        source=_experience.SRC_CHAT,
                        private=True,
                    )
                # 层 A：只关于她自己的那一句（无 who、非私人）。反思只读层 A。
                own = _experience.self_layer_text(reply, said)
                if own:
                    store.add(
                        _experience.KIND_ACTUAL,
                        own,
                        who="",
                        source=_experience.SRC_CHAT,
                        private=False,
                    )
            except Exception as exc:
                self._log.debug(f"{LOG_PREFIX} 经历记录失败，本轮跳过: {exc}")
        writer = getattr(self, "self_writer", None)
        if writer is None:
            return
        try:
            now = self.now_epoch()
            if getattr(self, "_self_reflect_pending", False):
                return
            if not writer.should_run(now):
                return
            self._self_reflect_pending = True
            task = self._spawn_background(
                self._self_reflect_once(
                    user_id=user_id, her_lines=(her_reply or "")[:400], now=now
                ),
                "self-reflect",
            )
            if task is None:
                self._self_reflect_pending = False
        except Exception as exc:
            self._self_reflect_pending = False
            self._log.debug(f"{LOG_PREFIX} 自我反思派发失败，本轮跳过: {exc}")

    async def _self_reflect_once(self, *, user_id: str, her_lines: str, now: float) -> None:
        try:
            writer = getattr(self, "self_writer", None)
            if writer is None:
                return
            ok = await writer.reflect(user_id=user_id, her_lines=her_lines, now=now)
            if ok:
                note_reason("self_reflect_ok", str(getattr(writer, "last_result", "") or ""))
            else:
                note_reason(
                    "self_reflect_skipped",
                    str(getattr(writer, "last_error", "") or "无新结论"),
                )
        except Exception as exc:
            self._log.debug(f"{LOG_PREFIX} 自我反思失败，本轮跳过: {exc}")
        finally:
            self._self_reflect_pending = False

    @staticmethod
    def _growth_hint(affection: float, energy: float = 50.0) -> str:
        """把好感/精力翻成一句人话，给面板数值旁做解读（不进注入、不主动发）。"""
        a = float(affection or 0.0)
        e = float(energy or 50.0)
        if a >= 80:
            rel = "她几乎把你当自己人了"
        elif a >= 60:
            rel = "她挺在意你"
        elif a >= 40:
            rel = "她对你有点好感，还端着"
        else:
            rel = "她跟你还不熟"
        if e < 35:
            body = "不过最近有点累"
        elif e > 75:
            body = "精神头还不错"
        else:
            body = "状态平平"
        return f"{rel}，{body}。"

    def growth_panel(self, user_id: str) -> str:
        """/成长：把后台已经记着的东西摆出来给人看（纯读，不建档、不注入、不主动发）。

        真机里这些数据一直在跑，但用户看不见：认识天数、关系阶段、聊过多少轮、
        好感、情绪事件、日程段数、心事数。这里只做汇总，不改任何状态。
        没有档案的人给一句引导，不凭空建一条（读路径纪律）。
        """
        from . import state_snapshot as _snapshot
        from .prompt_builder import PromptBuilder

        lines = [f"〔成长档案 · {self.char_name() or self.role_id}〕"]
        # 只读：没有 mood 条目就别 profile()（那会建档），直接引导。
        mood_raw = None
        try:
            if user_id:
                mood_raw = self.scope.peek_user(user_id, "mood", None)
        except Exception:
            mood_raw = None
        if not isinstance(mood_raw, dict) or not mood_raw:
            lines.append("还没有你们的档案——先聊起来，成长才会留下痕迹。")
            return "\n".join(lines)

        now = self.now_epoch()
        # 关系阶段走唯一真源 state_snapshot（stage_of 只许它调用），天数也用它的
        # 日历天口径——别自己拿秒差除，跨时区会差一天。
        try:
            _tz = self.clock.tz if getattr(self, "clock", None) else None
        except Exception:
            _tz = None
        rel = _snapshot.relation_of(mood_raw, now, tz=_tz)
        days = rel.days
        from .prompt_builder import PromptBuilder
        if rel.available and days > 0:
            lines.append("认识：" + PromptBuilder._days_line(now - (mood_raw.get("first_met") or now)))
        else:
            lines.append("认识：刚认识")
        lines.append(f"关系阶段：{rel.stage_name}")
        lines.append(f"聊过：{rel.turns} 轮")
        lines.append(f"好感度：{rel.affection:.1f}/100")
        try:
            logs = self.mood.logs(user_id, limit=0) or []
            lines.append(f"情绪事件：记着 {len(logs)} 条")
        except Exception:
            pass
        try:
            segs = self.schedule.display_segments()
            lines.append(f"日程：今天 {len(segs)} 段")
        except Exception:
            pass
        try:
            store = getattr(self, "psyche_store", None)
            n = len(store.state(user_id).active_concerns()) if store else 0
            lines.append(f"心事：惦记着 {n} 件")
        except Exception:
            pass
        # 阶段跃迁轨迹：只在档案里记过才显示，没有就不编。
        try:
            hist = self.scope.peek_user(user_id, "stage_history", []) or []
            if isinstance(hist, list) and hist:
                lines.append("走过的关系：" + " → ".join(str(x) for x in hist[-6:]))
        except Exception:
            pass
        return "\n".join(lines)

    def relationship_text(self, user_id: str) -> str:
        """给 /关系 看的纯读摘要；不建档、不注入。"""
        try:
            return relationships.panel_text(
                self._scope, user_id, char_name=self.char_name(), now=self.now_epoch()
            )
        except Exception as exc:
            return f"读取关系档案失败：{type(exc).__name__}"

    def relationship_set_profile(self, user_id: str, label: str, value: str):
        """给 /关系 资料 用；字段不认识返回 None。"""
        return relationships.set_profile_field(self._scope, user_id, label, value)

    def relationship_remember(self, user_id: str, content: str):
        return relationships.remember_by_user(self._scope, user_id, content, self.now_epoch())

    def relationship_forget(self, user_id: str, selector: str) -> bool:
        return relationships.forget_memory(self._scope, user_id, selector)

    def psyche_note_turn(self, user_id: str, *, user_text: str, her_reply: str) -> None:
        """一轮对话结束后，后台低频生成一条心理记录（不阻塞回复）。

        事件驱动 + 节流在 writer 里判；这里只负责把它丢进后台任务表。
        身体感觉标签从当前 soma 取，用于「身体—心理缝合」的生成提示。
        """
        writer = getattr(self, "psyche_writer", None)
        if writer is None:
            return
        try:
            body_tag = ""
            snap = self.soma.snapshot() or {}
            if float(snap.get("asleep", 0.0) or 0.0) >= 1.0:
                body_tag = "困，迷迷糊糊"
            elif float(snap.get("sleep_pressure", 0.0) or 0.0) > 70:
                body_tag = "有点困"
            elif float(getattr(self.energy, "energy", 50.0) or 50.0) < 30:
                body_tag = "没什么力气"
            self._spawn_background(
                writer.write_once(
                    user_id,
                    user_text=user_text,
                    her_reply=her_reply,
                    body_tag=body_tag,
                    local_hour=int(self.clock.now().hour),
                ),
                "psyche-write",
            )
        except Exception as exc:
            self._log.debug(f"{LOG_PREFIX} 心理生成派发失败，本轮跳过: {exc}")

    #: 契约的兜底重建间隔（秒）：即使输入摘要没变，也至少每分钟刷一次 time/day 这类
    #: 随时间走、但摘要里看不出来的字段（P2-06）。
    CONTRACT_MAX_AGE_SECONDS = 60.0

    def _contract_input_digest(self) -> tuple | None:
        """契约输入摘要（v3.0.0，P2-06）：便宜、只取「变了就值得重算整份契约」的几项。

        以前身体 tick 每轮都全量重算一遍契约（实测 3.28 ms/次/角色）；而 body_tick_seconds
        允许配到 15 秒，契约里的 body/day 大多在这个尺度上没变。摘要没变就复用上一份，
        变了立刻重建、最多晚 CONTRACT_MAX_AGE_SECONDS 兜底刷一次时间类字段。

        取不到（旧测试替身 / 内部异常）返回 None = 不做缓存、照旧每轮重算，行为不退化。
        这里调用的都是各服务里现成的只读快照方法，不推进身体、不写状态。
        """
        try:
            cfg = self.config
            now = self.clock.now()
            slot = self.schedule.current_slot() or {}
            slots = self.schedule.current_slots() or []
            weather = self.weather.snapshot() or {}
            parts: tuple = (
                round(float(self.energy.energy), 1),
                round(float(self.social.value), 1),
                now.strftime("%Y-%m-%d"),
                str(slot.get("start", "")),
                str(slot.get("event", "")),
                str(slot.get("location", "")),
                len(slots),
                str(slots[-1].get("event", "")) if slots else "",
                str(weather.get("env", "")),
                str(weather.get("notice", "")),
                str(self.clock.holiday() or ""),
                str(self.char_name() or ""),
                str(self.persona_label() or ""),
                bool(getattr(cfg, "soma_enabled", False)),
            )
            if bool(getattr(cfg, "soma_enabled", False)):
                snap = self.soma.snapshot() or {}
                parts += tuple(
                    round(float(snap.get(key, 0.0) or 0.0), 1)
                    for key in (
                        "sleep_pressure", "sleep_debt", "hunger", "discomfort",
                        "arousal", "social_desire",
                    )
                )
                parts += (bool(snap.get("asleep")),)
            try:
                outfit_info = self.outfit_info() or {}
                parts += (
                    bool(outfit_info.get("enabled")),
                    str(outfit_info.get("text", "")),
                )
            except Exception:
                parts += (False, "")
            return parts
        except Exception:
            return None

    def refresh_contract(self) -> dict | None:
        """重算并落盘导出给社交层的身体快照。

        只在真正有得看的变化时写：`generated_at` 每分钟都在动，拿它参与比较的话这个
        方法本身就变成常驻写盘源。时间字段会跟着一起刷新，但不单独触发写入。

        **门禁解耦（v3.0.0，联动 P1-C/P2-26）**：

        * `contract_enabled=false` 才整份停发并清空（总开关，用户明确不要联动）；
        * `soma_enabled=false` **不再**连带停发——契约里的 identity/日程/天气/节日/
          事件/作息/time/persona 与身体无关，社交层一直在用；以前把这个「多轴身体」
          开关的副作用当成整份契约的闸门，社交层还会把缺失误诊成「旧版 Core，升级到
          v2.14+」。身体块改由 `link.build_contract` 给中性表示，键名一个不变。
        """
        if not self.config.contract_enabled:
            # 契约总开关关闭：清空已有契约，避免社交层读到过期数据。
            previous = self._scope.get_self("contract")
            if previous is not None:
                try:
                    self._scope.set_self("contract", None)
                except Exception:
                    pass
            return None
        # v3.0.0（P2-06）：输入摘要没变就别重算整份契约；变了立刻重建，
        # 另外最多 CONTRACT_MAX_AGE_SECONDS 兜底刷一次（time/day 这类随时间走的字段）。
        digest = self._contract_input_digest()
        if digest is not None:
            try:
                age = time.monotonic() - float(self._contract_built_at)
            except (TypeError, ValueError):
                age = None
            if (
                digest == self._contract_digest
                and age is not None
                and age < self.CONTRACT_MAX_AGE_SECONDS
            ):
                return self._scope.get_self("contract")
        try:
            contract = build_contract(self)
        except Exception as exc:
            if self._log:
                self._log.warning(f"{LOG_PREFIX} 契约生成失败: {exc}")
            return None
        if not isinstance(contract, dict) or not contract:
            if self._log:
                self._log.warning(f"{LOG_PREFIX} 契约生成返回空字典")
            return None
        if digest is not None:
            # 记账必须落在「真的算出来了」之后：写在 build_contract 之前的话，一次失败
            # 就把摘要与时间戳推进到新值，接着 CONTRACT_MAX_AGE_SECONDS 内这里直接返回
            # 盘上的旧契约——既不重试、也不再告警，社交层读到的还是那份过期快照。
            self._contract_digest = digest
            self._contract_built_at = time.monotonic()
        previous = self._scope.get_self("contract")
        # 比较时排除「随时间自己走」的字段（generated_at/time 每分钟都在动，拿它们参与
        # 比较会让这个方法本身变成常驻写盘源）；其余字段变了就该重写——尤其 weather/
        # holiday/day/routine 这些**独立于身体**、社交层还要用的外部事实。以前只比
        # body/feelings/form/activity，于是天气变了契约却还留着旧值。
        #
        # `event` 必须在列：漏了它，装了新 Core 但契约里还留着旧结构时，
        # 新算出来的 event 键**永远写不进去**（其它键都没变 → 直接 return previous）。
        # 社交层于是永远拿不到「她刚经历了什么」，而且不报错。
        keys = (
            "body", "feelings", "activity",
            "ongoing", "wants", "day", "persona", "routine", "weather", "holiday",
            "event",
            # `wake` 与 `event` 同一个道理：醒来状态（睡着没有 / 惯性还剩几分钟）
            # 是 v2.28.0 才进契约的块，漏在这里的话，旧 state 里那份没有 wake 的契约
            # 会一直命中「其余键都没变 → return previous」，新块永远写不进去。
            "wake",
            # v2.28.9 新增的两个跨插件块：`identity`（她叫什么）/ `outfit`（穿着）。
            # 漏掉它们的话，旧 state 里只有旧契约时其余键都没变 → 直接 return previous，
            # 新块要等身体/天气顺带变化才可能落盘——升级后社交层可能几小时读不到名字。
            # `/拟人 设置 穿搭` 单独改 outfit 也同理：必须让它触发一次重写。
            "identity", "outfit",
            # v3.1.5 新增的两个证据卡块（由头 / 素材）。与上面同一个道理：旧 state 里
            # 没有这两键时，其余键都没变 → 直接 return previous，社交层就永远读不到
            # 卡，而且不报错。
            "opportunities", "materials",
            # v4.0.0 新增的日程成色块（来源 llm/template、闸门计数、是否够格当由头）。
            # 与上面同一个道理：漏在这里的话，旧 state 里那份没有 schedule 的契约会一直
            # 命中「其余键都没变 → return previous」，新块永远写不进去，而且不报错。
            "schedule",
            # v4.1.0 新增的亲密功能开关与门槛块。同样是新键：不列在这里，旧 state
            # 会一直认为「其余键都没变」而 return previous，社交层永远读不到 ccb。
            "ccb",
            # v4.3.0 新增的角色级自我认知块。同一个坑：不列进来，旧 state 里没有
            # self_view 时其余键都没变 → return previous，社交层永远读不到她的自我。
            "self_view",
        )
        try:
            if isinstance(previous, dict) and all(previous.get(key) == contract.get(key) for key in keys):
                return previous
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 契约比较失败: {exc}")
        try:
            self._scope.set_self("contract", contract)
        except Exception as exc:
            if self._log:
                self._log.warning(f"{LOG_PREFIX} 契约写入失败: {exc}")
            return None
        return contract

    def _apply_social_signals(self) -> None:
        """把社交层写回的信号并入身体。没装社交层时什么都没发生。"""
        # 未完事项账本刻意放在 `soma_enabled` 闸门**之前**：它记的不是身体状态，而是
        # 「跨轮还记得什么」。挂在闸门后面的话，关掉身体层的人会连记忆一起静默失去——
        # 这两件事没有因果关系，只是当初顺手写在同一个函数里。
        self._ingest_open_items()
        # 同理：按人扣好感写的是**情绪账本**，不是身体。关掉身体层的人照样该记
        # 「她主动找了 TA、TA 没回」——这条以前也在闸门后面，于是被静默跳过。
        self._apply_ignored_affection()
        try:
            target, at = self.signals.last_proactive(self.role_id)
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 读取社交信号失败: {exc}")
            target, at = "", 0.0
        # 她主动开口这件事不归身体层管：关掉生理层的人，同样该知道「她刚找过 TA」。
        # 主动消息走 `context.send_message`，不经过 respond 阶段、不产生消息事件，
        # 所以这里是它唯一能进 Core 的通道（社交层 v1.28.3 起把原文写进信号文件）。
        self._note_social_outgoing(target, at)
        if not self.config.soma_enabled:
            return
        try:
            streak = self.signals.ignored_streak(self.role_id)
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 读取社交信号失败: {exc}")
            return
        try:
            self.soma.set_social_feedback(streak)
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 应用冷落计数失败: {exc}")
        if at <= 0:
            return
        try:
            last_at = float(self._scope.get_self("_last_signal_proactive", 0.0) or 0.0)
            if at <= last_at:
                return
            self._scope.set_self("_last_signal_proactive", at)
            self.soma.note_proactive(at)
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 应用主动消息反馈失败: {exc}")

    def _note_social_outgoing(self, target: str, at: float) -> None:
        """把社交层发布的「她刚主动说了什么」补记进情绪账本与间隔账本。

        为什么需要绕这一道：主动消息走 `StarContext.send_message` →
        `platform.send_by_session`，不经过 respond 阶段、不产生消息事件，
        Core 收不到任何事件。没有这份信号，Core 会以为这个人一直在沉默：
        `process_interval` 把她主动那次接触整段吞掉（注入里出现
        「你们有 N 天没说话了」），`mood.spoke_log` 也看不到她主动开口。

        - 只在信号时间戳**前进**时记一次（旧文件里同一个 at 不重复记）；
        - 原文缺失（旧版社交插件）就只当没发生，不拿占位文本污染 `spoke_log`；
        - v3.0.0（联动 P2-3）起她说话记 `her_said_at`，**不再推进 `last_interaction`**：
          后者是「TA 上次说话」的兼容语义，被她的主动消息推前会让社交层误判对方刚说过话、
          掩盖真实沉默时长（它据此判冷淡/放弃/追问）。
        """
        uid = str(target or "").strip()
        try:
            at = float(at)
        except (TypeError, ValueError):
            return
        if not uid or at <= 0:
            return
        try:
            last_at = float(self._scope.get_self("_last_signal_spoke_at", 0.0) or 0.0)
        except Exception:
            return
        if at <= last_at:
            return
        # 先取文本、取到了再落去重时间戳：顺序反过来（v2.29.0 之前的写法）时，
        # 取文本抛一次异常就把这一次「她主动开口」永久吞掉——时间戳已经前进了，
        # 下一轮 at <= last_at 直接返回，账本里永远缺这一笔，且没有一行日志。
        try:
            text = str(self.signals.last_proactive_text(self.role_id) or "").strip()
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 取主动消息文本失败，下轮重试: {exc}")
            return
        try:
            # 取到了（或确定旧版插件没有文本）才算处理过：旧版社交插件永远没有文本，
            # 不该每轮重读 + 重试。
            self._scope.set_self("_last_signal_spoke_at", at)
        except Exception:
            return
        if not text:
            return
        try:
            readable = self.mood.readable(
                uid, False,
                enabled=self.config.mood_enabled,
                in_group=self.config.mood_enabled_in_group,
            )
        except Exception:
            readable = False
        if not readable:
            return
        try:
            self.mood.note_spoke(uid, text, at)
            # v3.0.0（联动 P2-3）：她开口推进 her_said_at；last_interaction 只属于
            # 「TA 上次说话」，这里不再动它（兼容语义不变 = 只加不改）。
            current = float(self.scope.get_user(uid, "her_said_at", 0.0) or 0.0)
            if at > current:
                self.scope.set_user(uid, "her_said_at", at)
            # P1：她主动说出口的话也进 ccb 的账（含社交层代发的主动消息）。
            self.note_her_words(uid, text, now=at)
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 记录她主动发的话失败: {exc}")

    def _ccb_finish_consent(self, user_id: str, state: Dict[str, Any], now: float, *, refused: bool = False) -> None:
        """End a consent proposal or active scene without touching ordinary reply text."""
        if refused:
            state["ccb_refused_at"] = float(now)
            state["ccb_pout_until"] = max(float(state.get("ccb_pout_until", 0.0) or 0.0), float(now) + _ccb.CCB_POUT_SECONDS)
        _ccb.reset_scene(state)
        _ccb.clear_consent(state)
        state["ccb_aftercare_until"] = max(float(state.get("ccb_aftercare_until", 0.0) or 0.0), float(now) + _ccb.CCB_CONTINUE_TIMEOUT_SECONDS)
        self._scope.mark_dirty()

    def _ccb_consent_user_turn(self, user_id: str, text: str, now: float) -> None:
        """Consume only the current user's consent response for a private CCB flow."""
        try:
            state = self._scope.user_state(user_id)
            current = _ccb.consent_state(state)
            if current == _ccb.CONSENT_CANDIDATE:
                _ccb.clear_consent(state)
                self._scope.mark_dirty()
                return
            if current in (_ccb.CONSENT_PROPOSED, _ccb.CONSENT_CONTINUE_PENDING):
                timeout = _ccb.CCB_CONTINUE_TIMEOUT_SECONDS if current == _ccb.CONSENT_CONTINUE_PENDING else _ccb.CCB_CONSENT_TIMEOUT_SECONDS
                if not _ccb._recent_stamp(state.get("ccb_consent_at"), now, timeout):
                    self._ccb_finish_consent(user_id, state, now)
                elif _ccb.detect_refusal_hard(text):
                    self._ccb_finish_consent(user_id, state, now, refused=True)
                elif _ccb.detect_consent(text):
                    if _ccb.accept_consent(state, now):
                        self._scope.mark_dirty()
                else:
                    self._ccb_finish_consent(user_id, state, now)
                return
            stage = float(state.get("ccb_stage", 0.0) or 0.0)
            if stage > 0.0 and current != _ccb.CONSENT_ACTIVE:
                self._ccb_finish_consent(user_id, state, now)
                return
            if current == _ccb.CONSENT_ACTIVE:
                if _ccb.detect_refusal_hard(text):
                    self._ccb_finish_consent(user_id, state, now, refused=True)
                elif _ccb.detect_intimacy(text) or _ccb.detect_consent(text):
                    state["ccb_activity_at"] = float(now)
                    self._scope.mark_dirty()
                else:
                    self._ccb_finish_consent(user_id, state, now)
        except Exception:
            return

    def _intimate_advance(self, user_id: str, text: str, now: float) -> None:
        """推进一轮场内兴奋度 / 先后完事 / 体力（源自 fish_heart）。

        调用条件是「ccb 已经在场景里且这一轮有新的输入」，其余判断全交给桥接层：
        这里不重复 ccb 的任何门槛，否则两处门槛迟早不同步（一处改了另一处没改，
        就会出现「ccb 说能、这一层说不能」静默失效）。

        取不到任何一项时静默返回：推进失败最多是这一轮热度不动，绝不能
        让消息处理链断在这里。
        """
        cfg = self.config
        if not bool(getattr(cfg, "intimate_enabled", False)):
            return
        try:
            state = self._scope.user_state(user_id)
            if not isinstance(state, dict):
                return
            profile = self._scope.peek_user(user_id, "mood")
            if not isinstance(profile, dict):
                profile = {}
            persona_prompt = self._persona_text() or ""
            try:
                energy = float(self.energy.energy)
            except Exception:
                energy = 100.0
            affection = float(profile.get("affection", 0.0) or 0.0)
            aggression = float(profile.get("aggression", 25.0) or 25.0)
            # 疲劳取「精力见底」那一侧：100 能量 → 0 疲劳，0 能量 → 100 疲劳。
            fatigue = max(0.0, min(100.0, 100.0 - energy))
            try:
                tired = bool(self.soma.wake_state().get("all_nighter_debt"))
            except Exception:
                tired = False
            self._intimate.advance(
                state,
                text=text,
                now=now,
                config=cfg,
                persona_prompt=persona_prompt,
                affection=affection,
                aggression=aggression,
                fatigue=fatigue,
                tired_sleep=tired,
            )
        except Exception:
            return

    def note_her_words(
        self, user_id: str, text: str, *, is_group: bool = False,
        now: float | None = None,
    ) -> None:
        """她**刚说出口**的话也进 ccb 的账（P1：双边）。

        为什么需要它：v2.28.5 之前 ccb 只有一个入口——**用户**说的话
        （`on_message` → `detect_occurrence`）。她先说出口的、她在场景里描述的、
        她主动开口的，一条都不算。于是「一辈子的次数」只有半本账，社交层
        「有没有和对方亲密过」也只能看到一半。

        两道闸，缺一不可：

        1. **只在场景里记**（`ccb_stage > 0`）。她的回复是从注入里长出来的，
           不设这道闸的话，模型复述一句内心状态就能自己把计数器刷上去——
           那是自证，不是发生。
        2. **她说「不要」是「不发生」**，不是「没记录」：记一笔 `ccb_refused_at`
           并结束场景，不计数。用的是严格词表（见 `ccb.detect_refusal_hard`），
           一次撒娇不该被判成拒绝。

        与用户那一路共用 `ccb_event_dedup_at`：一件事只记一次，谁先说都一样。
        """
        cfg = self.config
        body = str(text or "").strip()
        if not body:
            return
        # 她说话的时间与 ccb 无关：社交层要区分「TA 沉默多久」和「她多久前开过口」，
        # 所以这一笔在 ccb 闸门**之前**记（v3.0.0，联动 P2-3）。只加一个 user 级键。
        try:
            moment = self.now_epoch() if now is None else float(now)
            current = float(self._scope.peek_user(user_id, "her_said_at", 0.0) or 0.0)
            if moment > current:
                self._scope.set_user(user_id, "her_said_at", moment)
        except Exception:
            pass
        # 她**自己**刚说过身体上的事，就在这段时间内不再递身体事实（m08275 现场：
        # 她的每一句回复都在说小腹）。注入递一句「小腹坠着」→ 她说一遍 → 下一轮
        # 注入又递 → 她再说一遍，这是自我强化的循环；闸门在
        # prompt_builder._body_echo_quiet。这里只记「她说了」，不判断该不该说。
        try:
            if _body_voice.mentions_body(body):
                self._scope.set_self("body_echo_at", moment)
        except Exception:
            pass
        if not bool(getattr(cfg, "ccb", False)) or is_group:
            return
        try:
            if not self.mood.readable(
                user_id, False,
                enabled=cfg.mood_enabled,
                in_group=cfg.mood_enabled_in_group,
            ):
                return
        except Exception:
            return
        try:
            state = self._scope.user_state(user_id)
            # 
            # 放在拒绝判定之前：判姿势与拒绝互不影响，先记下来更省事。
            self._ccb_note_scene_text(user_id, body, moment, source="her")
            consent = _ccb.consent_state(state)
            if float(state.get("ccb_stage", 0.0) or 0.0) > 0 and consent != _ccb.CONSENT_ACTIVE:
                self._ccb_finish_consent(user_id, state, moment)
                return
            if _ccb.detect_refusal_hard(body):
                if consent in (_ccb.CONSENT_CANDIDATE, _ccb.CONSENT_PROPOSED, _ccb.CONSENT_ACTIVE, _ccb.CONSENT_CONTINUE_PENDING) or float(state.get("ccb_stage", 0.0) or 0.0) > 0:
                    self._ccb_finish_consent(user_id, state, moment, refused=True)
                return
            if consent == _ccb.CONSENT_CANDIDATE and _ccb.detect_consent_proposal(body):
                _ccb.mark_consent_proposal(state, moment)
                self._scope.mark_dirty()
                return
            if (consent == _ccb.CONSENT_ACTIVE or float(state.get("ccb_stage", 0.0) or 0.0) > 0) and _ccb.detect_consent_proposal(body):
                _ccb.request_continuation(state, moment)
                self._scope.mark_dirty()
                return
            if consent in (_ccb.CONSENT_PROPOSED, _ccb.CONSENT_CONTINUE_PENDING):
                return
            if float(state.get("ccb_stage", 0.0) or 0.0) <= 0:
                return
            if not _ccb.detect_occurrence(body):
                return
            if not _ccb.note_occurrence(state, moment):
                return
            self._note_intimate_in_schedule(moment)
            prof = self.mood.profile(user_id) or {}
            eff = _ccb.occurrence_effects(state, prof, refused=False)
            if "affection" in eff:
                self.mood.set_affection(user_id, eff["affection"])
            for key in ("libido", "aggression"):
                if key in eff:
                    prof[key] = eff[key]
            self._scope.mark_dirty()
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 记录她的话（亲密）失败: {exc}")

    # ─── 

    def ccb_body(self) -> dict:
        """她的静态身体档案（**角色级**，所有用户共享）。

        建好之后不再随每轮变化——这是用户明确要的「不管多久以后」。存 `self` 而不是
        `users.*`，否则 10 个用户就存 10 份一模一样的她的身体数据。

        v3.0.3（联动 main.py F6）：固定下来的判据是**配置值没变**，不是「键在不在」。
        原来用 `float(getattr(...) or 60)` 读敏感度，面板允许的 0 被 `or` 静默换成 60，
        而第一次写进档案之后永远不会再读配置——用户把敏感度改成 0、或改回别的值，
        档案都不动（改了个寂寞）。现在 0 是合法值（走 `_cfg_num`），配置和档案对不上
        就重算一次（纯计算，不动已经记下的账）。
        """
        cap_cm = self._cfg_num("ccb_body_depth_cap_cm", 14.0)
        sensitivity = self._cfg_num("ccb_body_sensitivity", 60.0)
        state = self._scope.self_state
        current = state.get(_ccb.BODY_KEY)
        if isinstance(current, dict) and "depth_cap_cm" in current:
            # 与 `body_profile` 同一个取整口径（上限夹 [1,18] 留 1 位、敏感度夹 [0,100] 取整），
            # 否则每轮都会因为 0.1 的浮点差判成「配置变了」而重建。
            want_cap = round(max(1.0, min(18.0, cap_cm)), 1)
            want_sens = int(max(0.0, min(100.0, sensitivity)))
            if (
                current.get("depth_cap_cm") == want_cap
                and current.get("sensitivity") == want_sens
            ):
                return current
            if self._log:
                self._log.info(
                    f"{LOG_PREFIX} 身体档案按新配置重建：深度上限 "
                    f"{current.get('depth_cap_cm')}→{want_cap}cm，敏感度 "
                    f"{current.get('sensitivity')}→{want_sens}"
                )
        profile = _ccb.body_profile(depth_cap_cm=cap_cm, sensitivity=sensitivity)
        self._scope.set_self(_ccb.BODY_KEY, profile)
        return profile

    def ccb_partner(self, user_id: str) -> dict:
        """对方（这个用户）的静态档案，**按人各一份**。同样初始化一次就固定。"""
        state = self._scope.user_state(user_id)
        length_cm = float(getattr(self.config, "ccb_partner_length_cm", 15.0) or 0.0)
        cap_cm = float(getattr(self.config, "ccb_body_depth_cap_cm", 14.0) or 14.0)
        # 「过深」是阈值判定，不参与动态计算：长度 × 最深阶段比例 <= 上限时，这一档
        # 永远不可达。以前默认值 13 < 14 就是这种情况，而配置面板里看不出来——
        # 只能靠一行启动日志说清楚。
        if not getattr(self, "_ccb_depth_warned", False) and not _ccb.depth_reachable(length_cm, cap_cm):
            self._ccb_depth_warned = True
            if self._log:
                self._log.warning(
                    f"{LOG_PREFIX} ccb_partner_length_cm={length_cm:g} 在身体上限 "
                    f"{cap_cm:g}cm 下永远到不了「过深」这一档；要恢复请调大长度或调小上限"
                )
        current = state.get(_ccb.BODY_LENGTH_KEY)
        if isinstance(current, dict) and "length_cm" in current:
            return current
        profile = _ccb.partner_profile(length_cm=length_cm)
        state[_ccb.BODY_LENGTH_KEY] = profile
        self._scope.mark_dirty()
        return profile

    def _ccb_persona_prompt(self) -> str:
        """当前生效人设的正文（人设源缓存里的那份）。拿不到就用上次取到的那份。

        安全闸和「判不判得出女角色」都要它：两处各取一遍，一旦有一处取到的是
        上一次的人设，就会出现「安全闸说没问题、性别判成男」这种自相矛盾的结论。

        v2.28.13：人设源偶尔会**暂时**取不到（还没加载完 / 加载失败 / 这一轮缓存
        没命中），原来会直接返回空串 —— 安全闸随之静默失效（线上日志里那行
        「拿不到人设正文，安全闸本轮不生效」）。现在把**最后一次取到的正文**记住，
        临时取不到时沿用它：人设没变过，沿用是安全侧；真的人设被清空/换掉时，
        下一次成功取到就会覆盖它。
        """
        try:
            source = getattr(self, "persona_source", None)
            snap = source.cached_persona(self.role_id) if source is not None else None
            prompt = str(getattr(snap, "prompt", "") or "")
        except Exception:
            prompt = ""
        if prompt.strip():
            self._ccb_persona_last = prompt
            return prompt
        return str(getattr(self, "_ccb_persona_last", "") or "")

    def ccb_persona_text(self) -> str:
        """安全闸/性别判定/物种识别共用的人设正文（带「上次取到的那份」兜底）。

        与 `_ccb_persona_prompt` 同一个来源，独立成公开方法是给
        `prompt_builder._persona_prompt_text` 用的——注入层和状态层必须读同一份，
        否则会出现「注入里按小马写、安全闸按人类判」。
        """
        return self._ccb_persona_prompt()

    def species_profile(self) -> dict[str, Any]:
        """物种/身体结构档案（缓存按人设正文 + 面板覆盖）。

        只读、判不出给空档；CCB 场景注入与契约导出共用这一份，避免两处各判一次
        出现「提示词说是小马、契约说是人类」。
        """
        try:
            prompt = self._ccb_persona_prompt() or self._persona_text()
        except Exception:
            prompt = ""
        try:
            override = str(getattr(self.config, "ccb_species", "") or "")
        except Exception:
            override = ""
        # v3.1.38：面板可以直接钉身体类型（human/hoof/paw/scale）。它比物种覆盖更
        # 细——「她是兽人但有手」这种靠词表永远猜不准，用户填一格就定了。
        try:
            body_override = str(getattr(self.config, "ccb_body", "") or "").strip()
        except Exception:
            body_override = ""
        if body_override not in (
            species.BODY_HUMAN,
            species.BODY_HOOF,
            species.BODY_PAW,
            species.BODY_SCALE,
        ):
            body_override = ""
        scope = getattr(self, "_scope", None)
        # **识别一次就固定**：认准了就写进角色状态，之后不再随人设文本抖动。
        # 只有面板覆盖值变了才重算（那是用户明确改的）；人设改了想重认，
        # 把 ccb_species 填一个值再清空即可。
        stored = None
        if scope is not None:
            try:
                stored = scope.get_self("species")
            except Exception:
                stored = None
        if (
            isinstance(stored, dict)
            and str(stored.get("_override") or "") == override
            and str(stored.get("_body_override") or "") == body_override
            and str(stored.get("label") or "").strip()
        ):
            return stored

        key = (prompt, override, body_override)
        cached = getattr(self, "_species_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == key:
            return cached[1]
        try:
            profile = species.detect(prompt, override=override)
        except Exception:
            profile = {"kind": "human", "label": "", "traits": [],
                       "confidence": 0.0, "terms": [], "source": ""}
        profile["_override"] = override
        profile["_body_override"] = body_override
        if body_override:
            # 手填优先：识别层给的 body 只在没有覆盖时才有意义。
            profile["body"] = body_override
        # 只在「真的认出来了」或「用户手填了」时才固化；人设还没加载时不写死成人类。
        try:
            if scope is not None and (
                override
                or body_override
                or float(profile.get("confidence") or 0.0) >= species.INJECT_MIN
            ):
                scope.set_self("species", profile)
        except Exception:
            pass
        self._species_cache = (key, profile)
        return profile

    def basics_profile(self) -> dict[str, Any]:
        """她的基础信息（名字/年龄/生日，v3.1.33）：状态里那一份 + 现算的年龄。

        为什么要有：用户原话「这个插件 没有给每个角色可以拥有一套基础信息 如年龄
        且也是会变得」。以前年龄只活在人设正文里，日程和聊天都读不到；现在第一次
        见到人设就从正文里认一次（只补空键，不覆盖用户改过的值），之后**年龄按生日
        现算**——跨年、过生日它自己就变，不需要任何定时任务去改状态。
        """
        from . import role_basics

        scope = getattr(self, "_scope", None)
        stored: dict[str, Any] = {}
        if scope is not None:
            try:
                raw = scope.get_self(role_basics.PROFILE_KEY)
                stored = dict(raw) if isinstance(raw, Mapping) else {}
            except Exception:
                stored = {}
        try:
            prompt = self._ccb_persona_prompt() or self._persona_text()
        except Exception:
            prompt = ""
        try:
            today = self.clock.now().strftime("%Y-%m-%d")
        except Exception:
            today = ""
        if prompt.strip():
            parsed = role_basics.parse_basics(prompt, today=today)
            merged = role_basics.merge_missing(stored, parsed)
            if merged != stored:
                stored = merged
                # 只在真的认出东西时才写：认不出来就空着，别替她编一个年龄。
                try:
                    if scope is not None:
                        scope.set_self(role_basics.PROFILE_KEY, stored)
                except Exception:
                    pass
        info = dict(stored)
        info["age"] = role_basics.age_at(stored, today)
        return info

    def ccb_safety(self) -> str:
        """人设安全闸的判定结果（缓存按人设正文，避免每轮重跑正则）。

        返回拒绝理由，空串表示允许。**从来没取到过人设**时放行——与
        `looks_female` 的「判不出按女」同向：拿不到不等于有风险；真正兜底的是
        总开关默认关闭。v2.28.13 起临时取不到会沿用上一次的正文（见
        `_ccb_persona_prompt`），只有"一次都没拿到过"才真的空着。

        **S7：放行但不能静默。** 一次都没取到人设时这道闸实际等于没生效，而用户
        只会觉得"功能怪怪的"。所以第一次遇到空人设就记一条 warning——排查时至少
        能在日志里看到它，而不是靠猜。
        """
        prompt = self._ccb_persona_prompt()
        cached = getattr(self, "_ccb_safety_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == prompt:
            return cached[1]
        if not prompt.strip() and not getattr(self, "_ccb_safety_warned", False):
            self._ccb_safety_warned = True
            if self._log:
                self._log.warning(
                    f"{LOG_PREFIX} 拿不到人设正文，安全闸本轮不生效（年龄/血缘判断被跳过）"
                )
        reason = _ccb.safety_block(prompt)
        self._ccb_safety_cache = (prompt, reason)
        return reason

    def ccb_settle(self, user_id: str, now: float) -> None:
        """收场结算：**欲望必须真的退下去**。

        旧行为是收场只扣 12 点精力，而亲近欲（ccb 的主门槛）不但不退，
        `occurrence_effects` 还会 +2/+3 —— 等于每做一次都自己给自己续火，
        下一次触发更近。那不成立。

        这里**只做一件事**：亲近欲按 `ccb_refractory_libido` 回落（默认 12，可配，
        0 = 不回落）。`peak` 不在这里记——由调用方（`emotion.py` 拿到 moment 之后）
        写账本，因为峰值只有那边看得到。

        只动 libido，不动好感——好感是长线，不该被一次性事件拉下来。

        `now` 只为兼容既有调用签名保留（调用方按位置传），本函数不用它。
        """
        drop = 0.0
        try:
            drop = float(getattr(self.config, "ccb_refractory_libido", 12.0) or 0.0)
        except (TypeError, ValueError):
            drop = 12.0
        if drop > 0:
            try:
                self.mood.note_refractory(user_id, drop)
            except Exception as exc:
                if self._log:
                    self._log.debug(f"{LOG_PREFIX} 欲望回落失败: {exc}")

    # -------------------- 亲密记忆待写队列 --------------------
    # 上限 200：一次请求最多补写 2 条（见 main.INTIMACY_WRITE_BATCH_MAX），但队列
    # 本身要能扛过一段没人说话的时间——收场之后往往正好没人再来，队列一丢，
    # 「她和他在那一场里做过」就永远进不了记忆（报告 P1）。
    INTIMACY_MEMORY_QUEUE_MAX = 200

    def queue_intimacy_memory(
        self,
        user_id: str,
        content: str,
        *,
        umo: str = "",
        key: str = "",
        occurred_at: float = 0.0,
        importance: float = 0.6,
    ) -> None:
        """把「这一场发生过」放进待写队列；同一场（key 相同）只留一条。

        为什么不在收场处直接 await 写库：那一层在情绪读路径上，被每条消息、
        每次重放调用；跨插件写回一旦卡住，回复也跟着卡。队列把「记录事实」
        与「忍受对面超时」拆开，失败也不丢——下一轮注入时还会再试。

        队列落盘（v4.3.0）：存在 `roles[role]["self"]["intimacy_pending"]`，
        重启 / 崩溃后仍然补写。重放安全靠幂等键：写成功后才 `drop` 并从盘上删掉，
        万一崩在两者之间，重启重放一次也只会被对面的幂等键挡掉，不会变成两条。
        """
        text = str(content or "").strip()
        if not text or not user_id:
            return
        stamp = str(key or "")
        if not stamp:
            # 没有稳定键就不入队：内容摘要会把「相似但不同场」的两场并成一条。
            if not self._intimacy_memory_warned and self._log:
                self._intimacy_memory_warned = True
                self._log.warning(f"{LOG_PREFIX} 亲密记忆缺少稳定键，本轮不记录")
            return
        try:
            moment = float(occurred_at or 0.0)
        except (TypeError, ValueError):
            moment = 0.0
        item = {
            "user_id": str(user_id),
            "content": text,
            "umo": str(umo or self._scope.get_self("last_umo", "") or ""),
            "key": stamp,
            "occurred_at": moment,
            "importance": float(importance),
        }
        # 同一场重复调用（一条消息触发多次读路径）只保留一条，位置更新到最后。
        self._intimacy_memory_queue = [
            old for old in self._intimacy_memory_queue
            if not (old.get("user_id") == item["user_id"] and old.get("key") == item["key"])
        ]
        self._intimacy_memory_queue.append(item)
        overflow = len(self._intimacy_memory_queue) - self.INTIMACY_MEMORY_QUEUE_MAX
        if overflow > 0:
            self._intimacy_memory_queue = self._intimacy_memory_queue[overflow:]
        self._save_intimacy_queue()

    def peek_intimacy_memory(self) -> Optional[dict]:
        """看队首那条（不弹出）：写成功才 drop，失败留在原处。"""
        return self._intimacy_memory_queue[0] if self._intimacy_memory_queue else None

    def drop_intimacy_memory(self, item: dict) -> None:
        """写成功之后移除；按对象身份比对，避免误删同键的新条目。"""
        if not self._intimacy_memory_queue:
            return
        if self._intimacy_memory_queue[0] is item:
            self._intimacy_memory_queue.pop(0)
        else:
            self._intimacy_memory_queue = [
                row for row in self._intimacy_memory_queue if row is not item
            ]
        self._save_intimacy_queue()

    def set_intimacy_flusher(self, flusher: Optional[Callable[..., Any]]) -> None:
        """注册「把待写队列真正写进记忆库」的回调（main 层提供，可 await）。"""
        self._intimacy_flusher = flusher

    def _load_intimacy_queue(self) -> None:
        """从角色 self 区恢复待写队列（v4.3.0）。

        单独成一个方法是为了能被「重启」测试直接调用：构造里只是调它一次，
        恢复规则（只留 dict、按上限截断）不依赖其它字段。
        """
        scope = getattr(self, "_scope", None)
        if scope is None:
            return
        try:
            pending = scope.get_self("intimacy_pending", [])
        except Exception:
            return
        if isinstance(pending, list):
            self._intimacy_memory_queue = [
                row for row in pending if isinstance(row, dict)
            ][-self.INTIMACY_MEMORY_QUEUE_MAX:]

    def _save_intimacy_queue(self) -> None:
        """队列落盘。失败只记日志：下一次入队/出队会再试。"""
        try:
            self._scope.set_self(
                "intimacy_pending", list(self._intimacy_memory_queue)
            )
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 亲密记忆队列落盘失败: {exc}")

    def _cfg_num(self, name: str, default: float) -> float:
        """读一个数值配置；缺失 / None / 坏值退回默认值。

        **0 是合法值**，所以不能用 `value or default`——面板上把
        `ccb_libido_rise` 调成 0 是「关掉涨幅这一道闸」，被 `or` 吞掉就变成
        "用默认的 4"了（`services/mood.py` 的 `_num_or` 已经为同一件事留过注释）。
        """
        try:
            raw = getattr(self.config, name, default)
            if raw is None:
                return float(default)
            return float(raw)
        except (TypeError, ValueError):
            return float(default)

    def intimacy_status(self, user_id: str) -> dict:
        """她对某个人的亲密状态：**只读快照**（状态页 / `/亲密状态` / 门面共用）。

        「只读」在这里有两条具体含义，少一条都会变成线上事故：

        1. **不建壳**：档案与计数一律走 `peek_user`，看完就走。`mood.profile()`
           会给没档案的人现建一份——门面是每轮都可能被问一句的入口，用它等于
           给每个问过的人都留一条永久空壳（`RoleScope.peek_user` 的注释里已经
           为这件事踩过一轮）。
        2. **不推进场景**：不写 `ccb_stage` / `ccb_satisfy` / `ccb_turns`，
           看状态不等于"又做了一次"。

        唯一的写动作是 `roll_day()` 的按天结账：跨天之后「当天次数」必须归零，
        否则昨天打满 8 次的人今天永远读回 8，`evaluate()` 永远 return None，
        场景再也不进行——用户看到的「计数不会变 + ccb 再也不触发」就是这条链。
        它每天最多触发一次，且只在真正跨天时 `mark_dirty()`。

        返回 `{}` 表示拿不到（没有 user_id / 内部异常），调用方按「不知道」处理。
        """
        uid = str(user_id or "").strip()
        if not uid:
            return {}
        cfg = self.config
        try:
            now = float(self.now_epoch())
        except Exception:
            now = time.time()

        # 有没有这个用户的条目：只用 peek 判断，判断本身不能把人建出来。
        # 一个条目里只要出现过任何一笔 ccb 账，就说明它是真实存在的老条目，
        # 可以安全地拿 `user_state()` 引用（它只 `setdefault`，不会新建）；
        # 否则用空 dict 现算——与「没有任何 ccb 记录」等价。这里要扫全部
        # `STATE_KEYS`：只扫几个"主键"的话，一个只有 `ccb_scene_score` /
        # `ccb_intimacy_at` 的条目会被当成不存在，刚拿到的模型分就被丢掉了。
        exists = any(
            self._scope.peek_user(uid, key) is not None for key in _ccb.STATE_KEYS
        )
        state = self._scope.user_state(uid) if exists else {}
        if exists and _ccb.roll_day(state, now, tz=self.clock.tz):
            self._scope.mark_dirty()

        mood = self._scope.peek_user(uid, "mood", None)
        mood = mood if isinstance(mood, dict) else {}

        def mood_num(key: str, default: float) -> float:
            raw = mood.get(key)
            if raw is None:
                return float(default)
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return float(default)
            return value if value == value else float(default)  # NaN

        initial_libido = self._cfg_num("mood_initial_libido", 34.0)
        initial_affection = self._cfg_num("mood_initial_affection", 46.0)
        libido = mood_num("libido", initial_libido)
        base_libido = mood_num("base_libido", libido)
        affection = mood_num("affection", initial_affection)
        base_affection = mood_num("base_affection", affection)
        try:
            energy = float(self.energy.energy)
        except Exception:
            energy = 100.0

        # 进门判断的两项输入与 `emotion._ccb_line` 同口径：模型分过期当"不知道"，
        # 兜底信号看 15 分钟内有没有亲密意图。只读快照里不新鲜的分等于没有。
        raw = _ccb.read_state(state) if state else {}
        scene_at = raw.get("ccb_scene_at", 0.0)
        scene_score = raw.get("ccb_scene_score", -1.0)
        if not _ccb.scene_score_fresh(scene_at, now):
            scene_score = -1.0
        intimacy_hint = (now - raw.get("ccb_intimacy_at", 0.0)) <= _ccb.CCB_INTIMACY_WINDOW

        # 她刚被强迫过：写侧把 `ccb_coerced_at` 放在 mood 子字典里，判定要和
        # `emotion.ccb_coerced_within` 用同一份逻辑，不然面板说"能进"、实际进不去。
        coerced = False
        try:
            from .emotion import ccb_coerced_within

            coerced = bool(ccb_coerced_within(state, now))
        except Exception:
            coerced = False

        snap = _ccb.scene_status(
            state,
            now,
            libido=libido,
            base_libido=base_libido,
            affection=affection,
            base_affection=base_affection,
            energy=energy,
            persona_prompt=self._ccb_persona_prompt(),
            safety_reason=self.ccb_safety(),
            coerced=coerced,
            scene_score=scene_score,
            intimacy_hint=intimacy_hint,
            libido_min=self._cfg_num("ccb_libido_min", _ccb.CCB_LIBIDO_MIN),
            libido_rise=self._cfg_num("ccb_libido_rise", _ccb.CCB_LIBIDO_RISE),
            affection_min=self._cfg_num("ccb_affection_min", _ccb.CCB_AFFECTION_MIN),
            affection_rise=self._cfg_num("ccb_affection_rise", _ccb.CCB_AFFECTION_RISE),
            affection_deep=self._cfg_num("ccb_affection_deep", _ccb.CCB_AFFECTION_DEEP),
            # 每日封顶没有配置项（`CCB_DAILY_MAX` 是常量），但状态页要说「今日 n/8」，
            # 所以照样走同一个参数，值来自模块常量。
            daily_max=_ccb.CCB_DAILY_MAX,
            tz=self.clock.tz,
        )
        enabled = bool(getattr(cfg, "ccb", False))
        allowed = _ccb.allowed_for(cfg, user_id)
        snap["enabled"] = enabled
        snap["allowed"] = allowed
        if not enabled:
            # 开关关着时整条功能不生效：历史数字照给（那是真的发生过），但
            # 「能不能进」一律给不能——说"能"就是骗人，而用户会照着它去试。
            snap["in_scene"] = False
            snap["stage_name"] = ""
            snap["cooldown_left"] = 0.0
            snap["aftercare_left"] = 0.0
            snap["can_enter"] = False
            # 用户看的文案不带配置键名：`ccb=false` 是面板里的变量名，
            # 对读状态页的人（可能就是这个用户）没有意义（联动 main.py F12）。
            snap["blockers"] = ["亲密场景没有开启。"]
        elif not allowed:
            # 名单外的人：历史数字照给（那是真发生过的），但「能不能进」与
            # 原因一律不谈——把亲近欲和差多少摆给朋友看，是这套名单要避免的事。
            snap["in_scene"] = False
            snap["stage_name"] = ""
            snap["cooldown_left"] = 0.0
            snap["aftercare_left"] = 0.0
            snap["can_enter"] = False
            snap["blockers"] = ["这部分没有对你开放。"]
        return snap

    def intimacy_rows(self, user_id: str) -> list[str]:
        """「亲密」段的每一行（`/你的状态` 与 `/亲密状态` 共用同一份数据与排版）。

        只装数字与中文说明，不装标题：两个入口的抬头不一样（状态页有自己的小标题，
        指令那边是「亲密 · uid」）。`cfg.ccb` 关着时返回空列表——那一段整个不出现。
        """
        if not user_id or not bool(getattr(self.config, "ccb", False)):
            return []
        if not _ccb.allowed_for(self.config, user_id):
            return []
        snap = self.intimacy_status(user_id)
        if not snap:
            return []
        rows: list[str] = []

        lib = float(snap.get("libido") or 0.0)
        base = float(snap.get("base_libido") or 0.0)
        lo = float(snap.get("libido_min") or 0.0)
        lo_cfg = float(snap.get("libido_min_config") or lo)
        need = float(snap.get("libido_rise_need") or 0.0)
        # 面板上配的门槛高于「基线 + 每天能涨的量」时按可达值算——这里把两个数
        # 都写出来，否则用户会以为是 bug（面板说他差 8 点，实际永远差不到）。
        reach_note = ""
        if lo_cfg - lo > 1e-6:
            reach_note = f"（面板 {lo_cfg:.0f} 超出可达上限，按可达值算）"
        rows.append(_status_row(
            "亲近欲", f"{lib:.0f}/50",
            f"基线 {base:.0f}，{_ccb.delta_text(lib - base)}"
            f" · 门槛 {lo:.0f}/Δ{need:.0f} → {_ccb.threshold_text(lib, base, lo, need)}"
            f"{reach_note}",
        ))
        # 好感那一行只提门槛：具体数值在上面「关系」段已经有了，重复一遍反而
        # 让「哪一行才是主数据」变模糊。
        aff = float(snap.get("affection") or 0.0)
        base_aff = float(snap.get("base_affection") or 0.0)
        aff_lo = float(snap.get("affection_min") or 0.0)
        aff_need = float(snap.get("affection_rise_need") or 0.0)
        rows.append(_status_row(
            "好感门槛", f"{aff:.0f}/100",
            f"门槛 {aff_lo:.0f}/Δ{aff_need:.0f}"
            f" → {_ccb.threshold_text(aff, base_aff, aff_lo, aff_need)}"
            f"（深入档 {float(snap.get('affection_deep') or 0):.0f}）",
        ))

        turns = int(snap.get("turns_today") or 0)
        daily_max = int(snap.get("daily_max") or 0)
        if snap.get("expired"):
            rows.append(_status_row(
                "场景", "已闲置过期",
                f"上次 {_ccb.duration_text(snap.get('last_ago'))}前，"
                f"她下一句话就会清掉 · 今日 {turns}/{daily_max}",
            ))
        elif snap.get("in_scene"):
            rows.append(_status_row(
                "场景", f"进行中 · {snap.get('stage_name') or '（阶段未知）'}",
                f"满足 {float(snap.get('satisfy') or 0):.0f}/100 · 今日 {turns}/{daily_max}",
            ))
        else:
            # 余韵不算「在场景里」（那时 ccb_stage 已经归零），由下面单独的余韵行说。
            rows.append(_status_row("场景", "未开始", f"今日 {turns}/{daily_max}"))

        # v2.28.11：这一场谁在动（只统计到场景里，不额外花 token）。
        if snap.get("in_scene"):
            try:
                her = int(float(self._scope.peek_user(user_id, "ccb_her_acts", 0.0) or 0.0))
                his = int(float(self._scope.peek_user(user_id, "ccb_his_acts", 0.0) or 0.0))
            except (TypeError, ValueError):
                her = his = 0
            if her + his > 0:
                rows.append(_status_row(
                    "谁在动", f"她 {her} · 他 {his}",
                    "这一场累计动作次数（只是记账，不参与判定）",
                ))

        aftercare = float(snap.get("aftercare_left") or 0.0)
        if aftercare > 0:
            rows.append(_status_row(
                "余韵", f"还剩 {_ccb.duration_text(aftercare)}", "刚收场，说话还软"
            ))
        cooldown = float(snap.get("cooldown_left") or 0.0)
        if cooldown > 0:
            rows.append(_status_row(
                "冷却", f"还要 {_ccb.duration_text(cooldown)}", "进新的一场要等这么久"
            ))

        done = int(snap.get("done_count") or 0)
        rows.append(_status_row("一辈子", f"{done} 次"))
        last_ago = float(snap.get("last_ago") or 0.0)
        if last_ago > 0:
            rows.append(_status_row("上次", f"{_ccb.duration_text(last_ago)}前"))

        blockers = [str(item) for item in (snap.get("blockers") or []) if str(item)]
        if snap.get("in_scene"):
            rows.append(_status_row("能进入", "（场景中，不适用）", "续场不受冷却/封顶限制"))
        elif snap.get("can_enter"):
            rows.append(_status_row("能进入", "能", "条件都够了"))
        else:
            rows.append(_status_row("能进入", "不能", "；".join(blockers) or "原因未知"))
        return rows

    def intimacy_text(self, user_id: str) -> str:
        """`/亲密状态` 的正文：与状态页同一份数据，只是带个头。

        排版交给 `intimacy_rows()`，两个入口共用——各拼一套的话，改了一处之后
        指令与面板说的就是两件事。
        """
        if not bool(getattr(self.config, "ccb", False)):
            # 不带配置键名（联动 main.py F12）：读这句话的是用户，不是维护者。
            return "亲密场景没有开启。"
        if not _ccb.allowed_for(self.config, user_id):
            return "这部分没有对你开放。"
        rows = self.intimacy_rows(user_id)
        if not rows:
            return "亲密场景没有开启，或没有可显示的数据。"
        return "\n".join([f"亲密 · {user_id}", *rows])

    def _ccb_gate_ok(self, user_id: str) -> bool:
        """亲密层的总闸：开关 + 白名单 + 安全闸 + 情绪层可读。

        以前这条判断在两处各写了一遍（记账一处、场景一处），而且两处**都不一样**：
        记账那处有白名单/安全闸/readable，场景那处只有 `cfg.ccb`。于是：
        白名单外的用户、低龄/血缘人设、情绪层关掉的角色，都能照样触发
        「场景内的姿势/位置感知与强制收场」——一边说"这里绝不可能发生"，
        一边在推进场景状态。这里收成一个入口，两边共用。
        """
        cfg = self.config
        if not bool(getattr(cfg, "ccb", False)):
            return False
        if not _ccb.allowed_for(cfg, user_id):
            return False
        if self.ccb_safety():
            return False
        try:
            return bool(
                self.mood.readable(
                    user_id,
                    False,
                    enabled=cfg.mood_enabled,
                    in_group=cfg.mood_enabled_in_group,
                )
            )
        except Exception:
            return False

    def _ccb_note_intimacy(self, user_id: str, text: str, now: float) -> None:
        """记一次"这句话有亲密意图"的时刻。

        它是**兜底信号**：模型分拿不到（没配分析 provider / 调用失败 / 这一批
        还没跑）时，进门判断退回它。只在"有没有"上做一次廉价判断，不承担
        主判断——主判断是模型给的 `scene` 分。
        """
        try:
            if not bool(getattr(self.config, "ccb", False)):
                return
            if not _ccb.allowed_for(self.config, user_id):
                return
            if not _ccb.detect_intimacy(text):
                return
            state = self._scope.user_state(user_id)
            state["ccb_intimacy_at"] = float(now)
            self._scope.mark_dirty()
        except Exception:
            pass

    def _ccb_note_scene_text(self, user_id: str, text: str, now: float, *,
                             source: str = "user") -> None:
        """从一句话里更新姿势 / 位置，并记进场景账本（B 的动态感知 + D 账本）。

        **两个来源都要扫**（`source` 只是日志标签）：
        姿势/位置绝大多数是**她自己**在正文里写出来的，只扫用户那句会漏掉大半。
        这是"判断好不好"最直接的一条改进。

        三件事按顺序做：
        1. 判姿势 / 位置（带否定护栏与歧义丢弃）；
        2. 只有当值**真的变了**才写状态、才记账（不记每一轮）；
        3. `ccb_scene_log_debug` 打开时，把"谁说的、命中哪个词、判成什么"
           写进 debug 日志——判错了才查得动，判不出才知道要不要加词。
        """
        try:
            if not bool(getattr(self.config, "ccb", False)):
                return
            cfg = self.config
            state = self._scope.user_state(user_id)
            if float(state.get("ccb_stage", 0.0) or 0.0) <= 0 or _ccb.consent_state(state) != _ccb.CONSENT_ACTIVE:
                return
            if _ccb.detect_discomfort(text):
                _ccb.mark_feedback_discomfort(state, now)
                self._scope.mark_dirty()
            debug = bool(getattr(cfg, "ccb_scene_log_debug", False))
            pose, pose_word = _ccb.detect_pose_detail(text)
            site, site_word = _ccb.detect_site_detail(text)
            if debug and self._log:
                self._log.info(
                    f"{LOG_PREFIX} 场景判定[{source}] 用户={user_id} "
                    f"姿势={_ccb.POSE_NAMES[pose] if pose is not None else '未判出'}"
                    f"(词={pose_word or '-'}) "
                    f"位置={_ccb.SITE_NAMES[site] if site is not None else '未判出'}"
                    f"(词={site_word or '-'}) 原文={str(text)[:40]!r}"
                )
            changed = False
            if pose is not None:
                try:
                    current_pose = int(float(state.get("ccb_pose", float(_ccb.POSE_UNKNOWN)) or 0))
                except (TypeError, ValueError):
                    current_pose = _ccb.POSE_UNKNOWN
                if pose != current_pose:
                    state["ccb_pose"] = float(pose)
                    _ccb.log_append(state, "pose", pose, now)
                    changed = True
            if site is not None:
                try:
                    current_site = int(float(state.get("ccb_site", float(_ccb.POSE_UNKNOWN)) or 0))
                except (TypeError, ValueError):
                    current_site = _ccb.POSE_UNKNOWN
                if site != current_site:
                    state["ccb_site"] = float(site)
                    _ccb.log_append(state, "site", site, now)
                    changed = True
            # v2.28.11：这一场谁在动。source 已经告诉我们是谁说的——
            # 她说的正文里的动作是她在动，用户那句里的动作是他在动。
            acts = int(_ccb.detect_action(text))
            if acts > 0:
                key = "ccb_her_acts" if source == "her" else "ccb_his_acts"
                try:
                    prev = int(float(state.get(key, 0.0) or 0.0))
                except (TypeError, ValueError):
                    prev = 0
                state[key] = float(prev + acts)
                state["ccb_last_actor"] = 1.0 if source == "her" else 2.0
                changed = True
            if changed:
                self._scope.mark_dirty()
        except Exception:
            # 纯增强项：判定失败绝不影响聊天主流程。
            pass

    def _ccb_end_if_stale(self, user_id: str, now: float) -> None:
        """场景的两个**强制收场**条件。

        1. 闲置太久：6 小时没人说话，那一场早就过去了。不收的话 `ccb_stage`
           会挂着过夜，第二天她还在"场景里"。
        2. 精力见底：低于 `CCB_ENERGY_MIN` 就强制结束。注意这与 v2.27.17 的
           「暂时条件不清场景」不同——那条讲的是**冷却/封顶/群聊**（还在场景里，
           只是这一轮进不去）；精力见底是**撑不下去了**，场景真的结束。
        """
        try:
            state = self._scope.user_state(user_id)
            consent = _ccb.consent_state(state)
            if consent in (_ccb.CONSENT_PROPOSED, _ccb.CONSENT_CONTINUE_PENDING):
                timeout = _ccb.CCB_CONTINUE_TIMEOUT_SECONDS if consent == _ccb.CONSENT_CONTINUE_PENDING else _ccb.CCB_CONSENT_TIMEOUT_SECONDS
                if not _ccb._recent_stamp(state.get("ccb_consent_at"), now, timeout):
                    _ccb.clear_consent(state)
                    self._scope.mark_dirty()
                return
            if float(state.get("ccb_stage", 0.0) or 0.0) <= 0:
                return
            idle = _ccb.scene_gap_expired(
                last_at=float(state.get("ccb_activity_at", 0.0) or 0.0) or float(state.get("ccb_last_at", 0.0) or 0.0), now=now
            )
            drained = False
            try:
                drained = float(self.energy.energy) < _ccb.CCB_ENERGY_MIN
            except (TypeError, ValueError, AttributeError):
                drained = False
            if idle or drained:
                _ccb.reset_scene(state)
                _ccb.clear_consent(state)
                state["ccb_aftercare_until"] = max(float(state.get("ccb_aftercare_until", 0.0) or 0.0), float(now) + _ccb.CCB_CONTINUE_TIMEOUT_SECONDS)
                self._scope.mark_dirty()
        except Exception:
            pass

    def _apply_ignored_affection(self) -> None:
        """把「她主动找了 TA、TA 没回」按人记进好感账本。

        v2.27.0 起社交层就写了 per-user 的 `ignored_by`，但这里一直只把角色级的
        streak 接到社交能量上——那条链路从未接线，于是「被冷落」只让她变冷淡，
        不会让她对具体某个人少一分喜欢。`note_ignored_by_peer` 内部按 `ignored_seen`
        增量去重，所以每轮重复调用是安全的。
        """
        try:
            # **读一次**，再按本角色的用户集合去取。原来是对每个用户各调一次
            # `ignored_by_uid`，而那个方法每次都 `read()` 一遍（路径拼装 + stat）：
            # 7062 个用户 = 7062 次 read，实测 1.5 秒。这段代码跑在**事件循环**上，
            # 于是每个 tick 都把整台 AstrBot 冻住一次——消息回不出去、LLM 不调用，
            # 看门狗日志里写的就是 `Event loop stalled for 30s`。
            #
            # v3.0.0（P2-08）：**反向遍历**信号里的 ignored_by 表，而不是每 tick 全量
            # 扫本角色的所有用户（生产 7806 人，每分钟一次 O(n)）。ignored_by 只有
            # 「她主动找过、没被回」的人才会出现，通常是个位数；语义完全等价——
            # 旧代码也只对 ignored 表里 >0 的人动手。
            #
            # 仍然只处理本角色**已有档案**的人：不认识的 uid 不在这里建档（旧行为）。
            ignored = self.signals.ignored_by_map(self.role_id)
            if not ignored:
                return
            scope = self.scope
            for uid, per in ignored.items():
                try:
                    count = int(per or 0)
                except (TypeError, ValueError):
                    continue
                if count <= 0:
                    continue
                # 这个用户在本角色状态里存在吗（旧行为只扫已有用户）。用 peek，不建档。
                known = scope.peek_user(uid, "mood") is not None or (
                    scope.peek_user(uid, "last_interaction") is not None
                )
                if not known:
                    continue
                self.mood.note_ignored_by_peer(uid, count)
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 应用按人冷落失败: {exc}")

    def _ingest_open_items(self) -> None:
        """把社交层发布的「她手上还开着的事」整本换进账本。

        **只在信号文件新鲜、且写方真的写了这个键时才换。** 文件不存在或过期时
        `open_items()` 返回 `None`，写方没写这个键时也是 `None`——那两种都表示「读不到」，
        不表示「全结了」。拿它当结论，社交层一停（或换回一个不写 `open_items` 的旧版本）
        她的未完事项就会被无声清空。那种情况下的兜底是 `life_log.OPEN_TTL_HOURS` 自己到期，
        不是这里替她做决定。

        整体替换（而不是并集）是这一层的核心：社交层那份列表**就是**「还开着」的定义，
        它不再发布某一条，那条就算结了。只增不减会退化成一份永远清不掉的账，
        表现就是「她一直在准备某件事」——过程系统以前锁死过的那副样子。
        """
        try:
            if not self.signals.is_fresh():
                return
            published = self.signals.open_items(self.role_id)
            # `None` = 写方根本没写这个键（旧版社交层 / 只写了别的信号）。
            # 那不是「全结了」，是「不知道」——拿它清账会把她的未完事项每轮清空一次。
            if published is None:
                return
            existing = self._scope.get_self(life_log.LIFE_KEY)
            merged = life_log.merge_open(
                self._clean_open_items(existing),
                self._clean_open_items(published),
                self.now_epoch(),
            )
            if merged != existing:
                self._scope.set_self(life_log.LIFE_KEY, merged)
        except Exception as exc:
            if self._log:
                self._log.debug(f"{LOG_PREFIX} 应用未完事项失败: {exc}")

    @staticmethod
    def _clean_open_items(items: Any) -> Any:
        """点名设备的未完事项不进账本（v3.1.30）。

        这本账会被渲染进提示词。社交层那份列表是「还开着」的定义，它会把
        「你咋知道我那手机坏了？」这种带着设备的条目一起发过来，等于教她认识手机；
        而日程那边早就把设备词挡在门外了。只认设备**物件**：「等 TA 回消息」这种
        讲人的事照留（那是真事，删了就是丢信息）。
        """
        try:
            from .services.schedule_content import object_issues
        except Exception:  # noqa: BLE001 - 判据加载失败时宁可不动账本
            return items
        if not isinstance(items, list):
            return items
        kept = []
        for item in items:
            text = item.get("text") if isinstance(item, dict) else item
            if isinstance(text, str) and object_issues(text):
                continue
            kept.append(item)
        return kept

    def life_items(self) -> list[dict[str, Any]]:
        """她手上还开着的那几件事。已经到期的在这里就被丢掉，不再往外递。

        过期只在这里**读时**过滤，不顺手写盘：这是读路径，读到一半改状态会让
        「看一眼」变成一次写操作。盘上那几条的死数据由 `_ingest_open_items`
        整体替换时一并清掉。
        """
        try:
            raw = self._scope.get_self(life_log.LIFE_KEY)
        except Exception:
            return []
        return self._clean_open_items(life_log.prune(raw, self.now_epoch()))

    def _drop_life_items_of(self, removed: set[str]) -> int:
        """把已经删掉的人从「她手上还开着的事」里一并抹掉。

        `delete_user()` 只删 `users` 那一格，而 life_log 是 `self` 状态里另一本账：
        条目里记着 uid，渲染时靠 uid 认名字。人被清掉之后条目还在，`_who()` 认不出
        名字只会让那行少个称呼——可一旦这个 uid 以后被重新用上（换号、同一 QQ 换了人），
        那条旧事就会被安到新来的人头上，说成「她手上还有件事没完：<新人的名字>」。
        所以删人时连账本一起清。

        只按 uid 精确匹配，不动形状（不用 `parse_open` 往返一遍：那会把畸形条目也一起
        洗掉，而这里只想删人）。返回删掉的条数。
        """
        if not removed:
            return 0
        try:
            raw = self._scope.get_self(life_log.LIFE_KEY)
        except Exception:
            return 0
        if not isinstance(raw, list):
            return 0
        kept = [
            item for item in raw
            if not (isinstance(item, dict) and str(item.get("uid", "") or "") in removed)
        ]
        dropped = len(raw) - len(kept)
        if dropped:
            self._scope.set_self(life_log.LIFE_KEY, kept)
        return dropped

    def snapshot(self, user_id: Optional[str] = None, refresh: bool = True) -> dict:
        # refresh=False 的契约是「只读」：注入路径一轮要问 5 次快照，每次都推进
        # 身体的话，光是「看一眼」就把睡意/饥饿改掉，而那一轮真正的推进只有一次。
        # 现在推进收敛到 refresh=True（以及 build_injection 开头那次 tick）。
        if refresh:
            self.energy.advance()
            if self.config.soma_enabled:
                self.soma.advance()

        now = self.clock.now()
        result = {
            "role_id": self.role_id,
            "time": now.isoformat(),
            "today": now.strftime("%Y-%m-%d"),
            "weekday": self.clock.weekday(),
            "city": self.clock.display_city,
            "energy": {
                "value": self.energy.energy,
                "max": self.energy.max_energy,
                "text": self.energy.describe(),
            },
            "cycle": self.energy.cycle_description(),
            "activity": self.schedule.current_activity(),
            "schedule": {
                "slots": self.schedule.current_slots(),
                "source": self.schedule.status()["source_text"],
            },
            "weather": self.weather.snapshot(),
            "social_energy": {
                "value": self.social.value,
                "text": self.social.text,
            },
        }
        if self.config.soma_enabled:
            result["soma"] = self.soma.snapshot()
        # 她手上这件事（过程服务的产物）：只读，没有过程时给空 dict，不凭空生成。
        try:
            process = self.process_state()
        except Exception:
            process = {}
        if process:
            result["process"] = process
        # 读路径不建档：`mood.profile()` 会给没有条目的人现建一条（含初始好感/亲近欲），
        # 于是任何调用方（面板、跨插件门面、`/你的状态`）问一句「TA 怎么样」
        # 就在 state.json 里给陌生人留一条永久条目（审核 F3）。条目不存在就省略这一段。
        if user_id and self._scope.peek_user(user_id, "mood", None) is not None:
            m = self.mood.profile(user_id)
            result["mood"] = {
                "affection": m["affection"],
                "libido": m["libido"],
                "aggression": m["aggression"],
                "label": self.mood.label(user_id),
            }
            result["nickname"] = self.mood.nickname(user_id)
        return result

    def process_state(self) -> dict:
        """她手上这件事的**只读**快照（不生成、不写盘），给状态页与诊断用。"""
        proc = self.process.peek()
        if not proc:
            return {}
        return {
            "name": str(proc.get("name", "") or ""),
            "phase": str(proc.get("phase", "") or ""),
            "text": self.process.describe(),
            "history": self.process.recent(3),
        }

    def body_lines(self) -> list[str]:
        """`/你的状态` 用的身体读数。这里给数字没问题，看的人是自己人。"""
        if not self.config.soma_enabled:
            return ["- 生理层：未开启（只有精力一个标量）"]
        snap = self.soma.snapshot()
        lines = [
            f"- 睡眠压力：{snap['sleep_pressure']:.0f}/100",
            f"- 睡眠债：{snap['sleep_debt']:.1f} 小时（次日精力起点 {self.soma.sleep_debt_penalty() * 100:.0f}%）",
            f"- 饥饿：{snap['hunger']:.0f}/100",
            f"- 躯体不适：{snap['discomfort']:.0f}/100",
            f"- 唤醒度：{snap['arousal']:.0f}/100",
            f"- 想找人说说话：{snap['social_desire']:.0f}/100"
            + ("（正在睡）" if snap["asleep"] >= 1 else ""),
        ]
        contract = self._scope.get_self("contract")
        if isinstance(contract, dict) and contract:
            lines.append(
                f"- 联动契约：v{contract.get('v', 1)}，已导出 {len(contract.get('feelings') or [])} 条体感"
            )
        else:
            lines.append(
                "- 联动契约：已关掉（contract_enabled=false）"
                if not self.config.contract_enabled else
                "- 联动契约：未生成（身体还没推进过，启动后等一轮再看）"
            )
        try:
            state = self.signals.status()
        except Exception:
            state = {}
        # 对接成不成在这就能看出来：没装、没写过、过期、在用，说法不一样（词表只一份）。
        lines.append("- 自主拟人社交：" + _social_state_line(state))
        return lines

    def status_lines(self, user_id: str, is_group: bool = False) -> list[str]:
        """`/你的状态`：分组的体检单。

        排版按「先看什么」来：一眼能看到时间/身体，下面再是关系与环境。不用 emoji
        ——emoji 堆多了反而看不清哪行是哪行，列对齐就够了。

        `is_group` 只影响「亲密」段：ccb 在群里是硬闸（`evaluate` 直接 None），
        群里当然也不该有「她这会儿在不在亲密场景里」这一屏——那正是用户要的
        「群里一句话都不许露」。
        """
        s = self.snapshot(user_id)
        now = self.clock.now()

        # 排版与 `/亲密状态` 共用（`_status_row`）：两处各写一份迟早对不齐。
        row = _status_row

        out: list[str] = [f"Humanoid Core · {self.role_id}"]
        # 地名可能真的不知道（联动 时钟 15：display_city 现在返回 str|None）——
        # 不知道就整段省掉，不能印一个 "None" 出来。
        _city = str(s.get("city") or "").strip()
        _head = f"{now.strftime('%Y-%m-%d %H:%M')} 星期{s['weekday']}"
        out.append(f"{_head}  ·  {_city}" if _city else _head)
        # 参照名称从哪来的：手动设的、人设里的、还是自动补的。补的也要看得见，
        # 不然「她怎么知道我叫她什么」这种事只能靠猜。
        info = self.char_name_info()
        if info.get("name"):
            out.append(row("她的名字", info["name"], info["source"]))


        out.append("")
        out.append("身体")
        out.append(row("精力", f"{int(s['energy']['value'])}/{int(s['energy']['max'])}", s['energy']['text']))
        soma = s.get("soma") or {}
        if soma:
            out.append(row("睡眠压力", f"{soma.get('sleep_pressure', 0):.0f}/100"))
            debt = float(soma.get("sleep_debt", 0) or 0)
            if debt > 0.05:
                out.append(row("睡眠债", f"{debt:.1f} 小时"))
            out.append(row("饥饿", f"{soma.get('hunger', 0):.0f}/100"))
            out.append(row("躯体不适", f"{soma.get('discomfort', 0):.0f}/100"))
            out.append(row("唤醒度", f"{soma.get('arousal', 0):.0f}/100"))
        if s.get("cycle"):
            out.append(row("生理", s["cycle"]))
        # 穿搭：跟天气一样是背景。看得到她此刻穿什么、以及这件是怎么来的。
        oi = self.outfit_info()
        if oi.get("enabled"):
            out.append(row("穿着", oi.get("text") or "（不注入）", oi.get("source", "")))

        out.append("")
        out.append("社交")
        if s.get("social_energy") and self.config.social_energy_enabled:
            out.append(row("社交能量", f"{int(s['social_energy']['value'])}%", s['social_energy']['text']))
        if soma:
            out.append(row("想找人说", f"{soma.get('social_desire', 0):.0f}/100"))
        act = s.get("activity") or {}
        if act:
            loc = str(act.get("location", "") or "").strip()
            out.append(row("此刻在做什么", str(act.get("name", "")),
                            (f"在{loc}，" if loc else "")
                            + f"已 {int(act.get('duration_minutes', 0) or 0)} 分钟"))
        # 过程服务：她手上这件事走到哪个阶段、刚做完什么。状态页看得到，注入里不带
        # （prompt_builder 明确不把日程/活动写进事实块）。
        proc = s.get("process") or {}
        if proc.get("text"):
            out.append(row("手上在做", str(proc["text"])))
            history = [str(x) for x in (proc.get("history") or []) if str(x)]
            if history:
                out.append(row("刚做完", "、".join(history[:2])))
        # 读路径不建档：`interest_state` 内部会 `mood.profile()`（读就建一条），
        # 而状态页只是「看一眼」。没有档案就当没有这三轴可看（审核 F3）。
        if user_id and self._scope.peek_user(user_id, "mood", None) is not None:
            try:
                axes = self.behavior.interest_state(user_id, self.now_epoch()) or {}
            except Exception:
                axes = {}
            if axes:
                out.append(row("注意力", "·".join(
                    f"{k} {float(axes.get(k, 0)):.0%}"
                    for k in ("care", "focus", "spare")
                ).replace("care", "在意").replace("focus", "上心").replace("spare", "余量")))

        # 亲密：只在 ccb 开着、私聊、有 user_id 时算一次。算在这里而不是等
        # 「有没有情绪档案」——用户的原话是「看不到亲近欲状态，完全不知道 bot
        # 有没有进入状态」，所以只要开关开着就该有一屏，档案没建也一样。
        intimate: list[str] = []
        if user_id and not is_group:
            try:
                intimate = self.intimacy_rows(user_id)
            except Exception as exc:
                intimate = []
                if self._log:
                    self._log.debug(f"{LOG_PREFIX} 状态页亲密段失败: {exc}")

        if user_id and "mood" in s:
            out.append("")
            out.append(f"关系 · {user_id}")
            out.append(row("好感度", f"{s['mood']['affection']:.1f}/100", str(s['mood']['label'])))
            try:
                _energy = float((s.get("energy") or {}).get("value", 50.0) or 50.0)
                out.append("　" + self._growth_hint(float(s['mood']['affection']), _energy))
            except Exception:
                pass
            # 只读：`user_state()` 读就建条目，状态页是读路径（审核 F3）。
            mood_raw = self.scope.peek_user(user_id, "mood", None) or {}
            if mood_raw:
                # ccb 开着时亲近欲由下面「亲密」段给（带基线/涨幅/门槛）。同一屏出现
                # 两个「亲近欲」而数字口径不同时，用户只会当成又一个 bug。
                # 名单外的人拿不到「亲密」段，这里也**不能**退回去给裸数字——
                # 那正是这份名单要挡住的东西（朋友关系里最不好解释的一项）。
                hidden_by_whitelist = (
                    bool(getattr(self.config, "ccb", False))
                    and not _ccb.allowed_for(self.config, user_id)
                )
                if not intimate and not hidden_by_whitelist:
                    out.append(row("亲近欲", f"{float(mood_raw.get('libido', 0)):.0f}/50"))
                out.append(row("攻击性", f"{float(mood_raw.get('aggression', 0)):.0f}/50"))
            try:
                # first_met 内部走 profile()（会建档），这里先确认条目存在。
                first_met = (
                    self.mood.first_met(user_id)
                    if self.scope.peek_user(user_id, "mood", None) is not None
                    else 0.0
                )
            except Exception:
                first_met = 0.0
            if first_met > 0:
                from .prompt_builder import PromptBuilder

                out.append(row("认识", PromptBuilder._days_line(self.now_epoch() - first_met),
                                "仅面板可见，不进上下文"))
            try:
                recent = self.mood.logs(user_id, limit=3)
            except Exception:
                recent = []
            if recent:
                out.append(row("情绪事件", f"最近 {len(recent)} 条",
                                str(recent[-1].get("event", ""))))

        # 亲密：只要 ccb 开着、是私聊、有 user_id 就露一段——不再等「有没有情绪档案」。
        # 用户的原话是「看不到亲近欲状态，完全不知道 bot 有没有进入状态」：这一段就是
        # 把状态机内部那套数字摊开给他看，包含「被哪道闸挡着」。
        if intimate:
            out.append("")
            out.append("亲密")
            out.extend(intimate)

        out.append("")
        out.append("环境")
        wx = s.get("weather") or {}
        if str(wx.get("weather", "") or ""):
            out.append(row("天气", str(wx["weather"])))
        elif str(wx.get("env", "") or ""):
            out.append(row("天气", "未取到", str(wx["env"])))
        segs = self.schedule.display_segments()
        active = self.schedule.active_segment()
        out.append(row("日程", f"今天 {len(segs)} 段", self.schedule.source_text))
        if active:
            out.append(row("", f"当前 {active.get('start', '')}-{active.get('end', '')}",
                            f"{active.get('event', '')}"))

        out.append("")
        out.append("联动")
        contract = self._scope.get_self("contract")
        out.append(row("契约", "已生成" if contract else "未生成",
                       "供自主拟人社交读取"))
        state = {}
        try:
            state = dict(self.signals.status() or {})
        except Exception:
            state = {}
        # 五种状态的说法统一在 `_social_state_line` 里（以前这里与 body_lines 各写一份，
        # 措辞不同、还漏了 no_data_root；认不出的状态也不再吐英文原文）。
        out.append(row("社交插件", _social_state_line(state)))
        return out

    def schedule_text(self) -> str:
        """她今天过出来的日程：已过完的段 + 当前段，没有预排的未来。"""
        now = self.clock.now()
        segs = self.schedule.display_segments()
        who = self.persona_label()
        head = f"📅 {now.strftime('%Y-%m-%d')} 她今天过出来的日程（{self.schedule.source_text}"
        head += f"，人设：{who}）：" if who else "）："
        lines = [head]
        if not segs:
            lines.append("（今天还没有排出来的时段）")
        active = self.schedule.active_segment()
        for slot in segs:
            mark = "▶" if active is not None and slot.get("start") == active.get("start") else " "
            # 睡眠段的梦附在行尾（C1）：`/查看日程` 是最直接能看到「她昨晚梦到什么」的地方。
            dreams = [
                str(x).strip()
                for x in (slot.get("dreams") or [])
                if str(x or "").strip()
            ][:3]
            dream_text = f"（梦：{'；'.join(dreams)}）" if dreams else ""
            lines.append(
                f"{mark} {slot.get('start', '')}-{slot.get('end', '')}  "
                f"【{slot.get('event', '')}】@{slot.get('location', '')}{dream_text}"
            )
        carry_end = self.schedule.carry_end_text()
        if carry_end:
            lines.append(f"（当前这段觉会睡到明天 {carry_end}）")
        lines.append("（动态日程：只排到当前这段，之后的事到了再决定）")
        if self.schedule.generating:
            lines.append("（正在决定下一段…）")
        return "\n".join(lines)

    def _loop_specs(self):
        """后台循环清单：(协程工厂, 任务名)。

        抽成一张表是为了让「重启死循环」和「启动」用同一份名单——两处各写一份
        迟早会漏掉新加的循环。
        """
        return (
            (self._social_loop, "social-recovery"),
            (self._weather_loop, "weather-refresh"),
            (self._schedule_loop, "schedule-refresh"),
            (self._body_loop, "body-tick"),
            (self._process_loop, "process-tick"),
            (self._maintenance_loop, "data-maintenance"),
        )

    def _live_loop_names(self) -> set[str]:
        """当前真正在跑（未结束）的循环名。"""
        prefix = f"humanoid-{self.role_id}-"
        names: set[str] = set()
        for task in list(self._tasks):
            if task.done():
                continue
            name = task.get_name()
            if name.startswith(prefix):
                names.add(name[len(prefix):])
        return names

    def restart_dead_loops(self) -> list[str]:
        """把异常退出、已经不在跑的后台循环重新拉起来，返回重启了哪些。

        原来 `_on_task_done` 只打一条 warning：某个循环抛异常死掉之后 `_started`
        还是 True，`get_or_create` 看到实例在缓存里就什么都不做，于是这个角色
        剩下的循环还活着、死掉的那个**永远不回来**，也没有第二条日志会提到它。
        实测线上就是这么来的：日程四天没刷新（`schedule_source` 一直停在
        template）、身体循环停摆 20 小时（`last_tick` 冻住），而进程、插件、
        state.json 看上去全都正常。
        """
        if not self._started or self._stop_event.is_set():
            return []
        live = self._live_loop_names()
        restarted: list[str] = []
        for factory, name in self._loop_specs():
            if name in live:
                continue
            if self._spawn_background(factory(), name) is not None:
                restarted.append(name)
        return restarted

    async def start(self) -> bool:
        """起 6 个后台循环；返回是否真的起来了。

        `stop()` 之后 `_stop_event` 一直置着，`_spawn_background` 会把 6 个循环全部
        拦下，而 `_started` 已经被置 True——调用方以为「启动成功」，后续再 start() 也
        被上面那句挡掉、永远起不来。所以这里明确报失败（False）并记 warning，
        不再是一条静悄悄的 info。
        """
        if self._started:
            return True
        if self._stop_event.is_set():
            self._log.warning(
                f"{LOG_PREFIX} 角色 {self.role_id} 已收到停止信号，start() 不会起任何后台循环"
            )
            return False
        # 启动是**原子**的：`_started` 先落，再起循环/初始化日程。任何一步抛异常
        # 都必须把 `_started` 退回 False 再抛——否则实例永久停在「_started=True
        # 但一个循环都没跑」，调用方（role_manager 的失败重试）再调 start() 会被
        # 开头那句 `if self._started: return True` 直接挡掉，重试等于没重试。
        #
        # 失败时只回收**本次**起的任务，**不调 stop()**：`stop()` 第一件事就是置
        # `_stop_event`，而本函数开头看到它已置就 return False——用 stop() 清理等于
        # 把重试机制自己废掉。这里 cancel + gather 完，`_tasks` 由 `_on_task_done`
        # 自己摘干净，重试时不会出现两份同名循环（两个 social_loop 会双倍写 state）。
        self._started = True
        spawned: list[asyncio.Task] = []
        try:
            for factory, name in self._loop_specs():
                task = self._spawn_background(factory(), name)
                if task is not None:  # 停止信号竞态窗口里会返回 None
                    spawned.append(task)
            self.schedule.current_slots()
            # 基础信息（v3.1.33）：启动时先认一次名字/年龄/生日。不能只等她第一次
            # 真去生成日程——全天靠兜底段的角色可能一天都不生成，那这份档案就永远
            # 空着，提示词里也永远没有「她多大」。
            try:
                self.basics_profile()
            except Exception:
                pass
            self.schedule.seed_first_segment()
        except BaseException:
            self._started = False
            for task in spawned:
                task.cancel()
            if spawned:
                await asyncio.gather(*spawned, return_exceptions=True)
            raise
        self._log.info(f"{LOG_PREFIX} 角色 {self.role_id} 已启动")
        return True

    async def stop(self):
        # 顺序有讲究：先关启动标志、再置停止事件——`_spawn_background` 之后不可能再
        # 新建任务；然后反复 cancel+gather，**直到 `_tasks` 真的没有未完成任务为止**。
        # 原来只取消一轮就 clear：快照与 clear 之间新建的任务逃逸出去，继续写 state.json。
        self._started = False
        self._stop_event.set()
        while True:
            pending = [task for task in self._tasks if not task.done()]
            for task in pending:
                task.cancel()
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)
        # 让 done 回调跑一轮（它们负责读异常并把自己摘掉），剩下的补读一次结局。
        await asyncio.sleep(0)
        for task in list(self._tasks):
            if task.done():
                self._on_task_done(task)
        self._tasks.clear()
        self._log.info(f"{LOG_PREFIX} 角色 {self.role_id} 已停止")

    async def _maintenance_loop(self):
        """定期把长期不活跃用户的历史情绪数据从 state.json 里掉掉。

        没说话的用户会留下 mood_logs（每人最多 28 条）等数据，而用户条目只增不减，
        整个文件又是全量重写，不清理会让落盘开销随用户数线性增长。
        """
        while not self._stop_event.is_set():
            try:
                # 删人之前先记下名册：`prune_expired()` 内部会 `delete_user()`，而它只
                # 删 users 那一格，`self.life_log` 里记着同一个人 uid 的未完事项还留着。
                # 这里用前后差集求出「这一轮被删掉的人」，再把账本里他们的条目一并清掉。
                before = set(self._scope.all_user_ids())
                pruned = self.mood.prune_expired()
                removed = before - set(self._scope.all_user_ids())
                dropped = self._drop_life_items_of(removed)
                if dropped:
                    self._log.info(
                        f"{LOG_PREFIX} 角色 {self.role_id} 删掉 {len(removed)} 个用户，"
                        f"连带清掉 {dropped} 条他们的未完事项"
                    )
                if pruned:
                    self._log.info(
                        f"{LOG_PREFIX} 角色 {self.role_id} 清理了 {pruned} 个过期用户的情绪数据"
                    )
                # 情绪要真的随时间退下去（v4.1.0）。此前 decay_all 只有定义、没有任何
                # 周期调用：只在读某个人时才顺手衰减一下（api/on_message 路径），于是
                # 「我今天心情不好」能一整天不落下来——没人来看她，情绪就冻在那里。
                # 挂在这个每小时跑一次的维护循环里，理由：
                #   1) 不新起后台任务，stop() 的取消名单不用改；
                #   2) 衰减本身按「距上次衰减的时间」算，一小时一次的粒度足够平滑；
                #   3) mood_enabled 关掉时 decay_all 直接返回 0，不会白遍历。
                # 失败只记日志：清理和衰减都不该让维护循环死掉（它一死，过期数据也
                # 不再清理，state.json 会一路涨）。
                # 亲密记忆补写（v4.3.0）：收场之后往往正是没人再说话的时候，请求钩子
                # 不会跑；队列已落盘，这里每小时推一次，失败留队下一轮再试。
                if self._intimacy_flusher is not None and self._intimacy_memory_queue:
                    try:
                        await self._intimacy_flusher(self)
                    except Exception as exc:
                        self._log.debug(
                            f"{LOG_PREFIX} 亲密记忆补写失败，留队下一轮: {exc}"
                        )
                try:
                    decayed = self.mood.decay_all()
                except Exception as exc:
                    self._log.warning(f"{LOG_PREFIX} 情绪衰减失败: {exc}")
                else:
                    if decayed:
                        self._log.debug(
                            f"{LOG_PREFIX} 角色 {self.role_id} {decayed} 个用户的情绪随时间回落"
                        )
            except Exception as exc:
                self._log.warning(f"{LOG_PREFIX} 过期数据清理失败: {exc}")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=MAINTENANCE_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                pass

    def _body_interval(self) -> float:
        """身体/过程循环的间隔（秒）：配置坏值退回 60，下限 15（与旧行为一致）。"""
        try:
            return max(15.0, float(self.config.body_tick_seconds))
        except Exception as exc:
            if self._log:
                self._log.warning(
                    f"{LOG_PREFIX} 身体推进间隔不可用（{exc!r}），本轮用默认 60 秒"
                )
            return 60.0

    async def _process_loop(self):
        """过程推进：她手上的事自己会走完、会换阶段。

        没有这个循环，`ProcessService` 就只是一个躺在文件里的类（此前全项目零实例化）：
        `current_process` 永远停在生成那一刻的第一阶段。单轮出错只记一条，绝不把循环带走。
        """
        # v3.0.0（P2-07）：按 monotonic 的**下一截止时刻**调度，而不是「干完活再等 interval」
        #（后者实际周期 = 耗时 + interval，系统性偏长，且耗时抖动会累积成漂移）。
        # 每次加一个小 jitter（≤1s），避免多角色同相位抖动。
        rng = random.Random()
        next_at = time.monotonic()
        while not self._stop_event.is_set():
            try:
                self.process.tick()
                if self.process.pending_update:
                    await self.process.update_async()
            except Exception as exc:
                self._log.warning(f"{LOG_PREFIX} 过程推进失败: {exc}")
            interval = self._body_interval()
            next_at += interval
            now = time.monotonic()
            if next_at < now:
                # 落后一个整周期以上（休眠/事件循环被长期占住）：不补跑，直接对齐此刻。
                next_at = now
            delay = max(0.0, next_at - now) + rng.uniform(0.0, min(1.0, interval * 0.05))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _body_step(self) -> None:
        """推进一格身体。抽出来是为了能被**单步**调用：整条 `_body_loop` 是个死循环，
        而「关掉身体层之后社交信号还进不进得来」这件事必须在测试里跑一次真路径，
        光看调用点缩进是测不出来的。"""
        cfg = self.config
        started = time.monotonic()
        try:
            if cfg.soma_enabled:
                self.soma.advance()
                # 每步之间把控制权交还事件循环：这几步都是同步 IO / 计算，连在一起
                # 跑就会把消息处理整段冻住（`sleep(0)` 只是让出，不真的睡）。
                await asyncio.sleep(0)
            # 社交信号**不归身体层管**，所以必须在 `soma_enabled` 闸门之外：
            # `_apply_social_signals` 自己的注释（见 997-1000）早就写明「未完事项账本
            # 刻意放在闸门之前」，可它的唯一调用点却挂在闸门里面——关掉身体层的人
            # 于是连「跨轮还记得什么」一起静默失去，而那两件事没有因果关系。
            self._apply_social_signals()
            await asyncio.sleep(0)
            self.energy.advance()
            self.energy.advance_cycle()
            await asyncio.sleep(0)
            self.refresh_contract()
        except Exception as exc:
            self._log.warning(f"{LOG_PREFIX} 身体推进失败: {exc}")
        elapsed = time.monotonic() - started
        if elapsed > 2.0:
            # 留一条线：以后再往身体推进里塞同步重活，日志里能直接看到秒数，
            # 不用再去翻 event_loop_watchdog 的线程栈。
            self._log.warning(
                f"{LOG_PREFIX} 身体推进耗时 {elapsed:.1f} 秒（事件循环被占用，消息要排队）"
            )

    async def _body_loop(self):
        """身体的时间必须自己流动。

        v2.13.2 里精力、饥饿、久坐全部挂在 on_message 上：没人说话的那十几个小时里
        她不会困也不会饿。这个循环不依赖消息，同时把生理周期按天推下去。
        """
        # v3.0.0（P2-07）：同 _process_loop，按 monotonic 下一截止时刻调度 + 小 jitter。
        # 旧写法「等 _body_step 跑完再等 interval」让 body_tick_seconds 名义 60 秒、实际
        # 60+耗时，多角色还会同相位抖动。
        rng = random.Random()
        next_at = time.monotonic()
        while not self._stop_event.is_set():
            await self._body_step()
            interval = self._body_interval()
            next_at += interval
            now = time.monotonic()
            if next_at < now:
                next_at = now
            delay = max(0.0, next_at - now) + rng.uniform(0.0, min(1.0, interval * 0.05))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _social_loop(self):
        # 恢复循环**委托** `SocialEnergyService.run_recovery_loop`：这条路径原来只写在
        # 服务里、没有任何调用点（生产走的是这里的复制品），两边早晚会改歪。
        await self.social.run_recovery_loop(self._stop_event)

    async def _weather_loop(self):
        while not self._stop_event.is_set():
            try:
                await self.weather.refresh_async()
            except Exception as exc:
                if self._log:
                    self._log.warning(f"{LOG_PREFIX} 天气刷新出错: {exc}")
            cfg = self.config
            try:
                interval = max(60.0, float(cfg.weather_refresh_minutes) * 60)
            except Exception as exc:
                self._log.warning(f"{LOG_PREFIX} 天气刷新间隔不可用（{exc!r}），本轮用默认 3600 秒")
                interval = 3600.0
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _schedule_loop(self) -> None:
        """动态日程：每 30 秒检查「是否该决定下一段」。

        无有效段或当前段自然结束时生成下一段；清醒段睡眠压力越线或已记录的明确打断
        可以提前评估。跨天与跨夜结转仍由服务处理，睡眠段会原样接到明天。
        """
        while not self._stop_event.is_set():
            try:
                self.schedule.request_refresh()
            except Exception as exc:
                self._log.warning(f"{LOG_PREFIX} 日程后台检查失败: {exc}")

            # 她自己的素材（v3.0.10）：人设第一次出现（或改了）时在后台按她生成一批，
            # 和日程生成分开跑——换段那次调用仍然只问一次模型。指纹没变时这里只读一次
            # 盘，什么都不做；失败也只是继续用原来的池子。
            try:
                self.schedule.ensure_role_materials()
            except Exception as exc:
                self._log.warning(f"{LOG_PREFIX} 角色专属素材检查失败: {exc}")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
