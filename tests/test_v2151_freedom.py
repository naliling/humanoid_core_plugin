"""v2.15.1 的两条底线：插件只给身体，不替她说话、不给她立规矩；时区不许静默退化。

第一组断言几乎全是负向的：这类东西写坏了不会报错，只会让她的话变成插件写的句子，
或者让她说的时间与配置里的城市差几个小时，从聊天里根本看不出来。
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from humanoid import clock as clock_module
from humanoid.clock import Clock, now_in_city, resolve_zone, resolve_zone_name
from humanoid.config import HumanoidConfig
from humanoid.core_instance import HumanoidCoreInstance
from humanoid.data.cities import CITY_TO_TIMEZONE, DEFAULT_CITY_PLACEHOLDER, lookup_city_time
from humanoid.data.cities import resolve_zone_name as table_zone
from humanoid.link import build_contract
from humanoid.prompt_builder import (
    FRAMING_TEXT,
    MARK_PREFIX,
    PromptBuilder,
)
from humanoid.state import StateStore

from .fakes import FakeContext, FrozenClock, RecordingLogger

TZ = ZoneInfo("Asia/Shanghai")
MOMENT = datetime(2026, 8, 22, 15, 20, tzinfo=TZ)
TODAY = MOMENT.strftime("%Y-%m-%d")

# 插件不该出现在模型眼前的说法：台词、禁令、以及「这一轮必须怎样」的调度口吻。
BANNED = (
    "不要",
    "不应回复",
    "必须",
    "控制在",
    "别超过",
    "别展开",
    "别念",
    "别反复",
    "回一句",
    "提一句",
    "明天再聊",
    "简短回应",
    "只说一两句",
    "这一轮",
    "语气要",
    "保持距离就好",
    "说话会短",
)


def cfg(**overrides) -> HumanoidConfig:
    return HumanoidConfig.from_raw({"timezone_city": "北京", **overrides})


class InjectionFreedomTest(unittest.TestCase):
    """把身体推到极端，看注入里会不会又长出禁令与台词。"""

    def core(self, mode: str = "low", **conf) -> HumanoidCoreInstance:
        store = StateStore(Path(tempfile.mkdtemp()) / "state.json", lambda: 0.01)
        store.load(TODAY, 28)
        config = cfg(inject_activity_context=mode, **conf)
        core = HumanoidCoreInstance(
            role_id="bot1",
            state_store=store,
            config_provider=lambda: config,
            logger=RecordingLogger(),
            stop_event=asyncio.Event(),
            resolver=FakeContext(),
            gateway=None,
        )
        core.clock = FrozenClock(MOMENT)
        return core

    def wrecked_body(self, core) -> HumanoidCoreInstance:
        """困到极点 + 饿 + 难受 + 刚被冷落：这几条轴最容易让插件开始下命令。"""
        core.soma.data.update(
            {
                "sleep_pressure": 96.0,
                "sleep_debt": 9.0,
                "hunger": 95.0,
                "discomfort": 80.0,
                "arousal": 10.0,
                "social_desire": 0.0,
                "ignored_streak": 4,
            }
        )
        core.soma.data["asleep"] = 1.0
        return core

    def test_extreme_body_writes_no_commands(self):
        for mode in ("low", "full", "mood_only"):
            core = self.wrecked_body(self.core(mode=mode))
            text = core.build_injection("42", is_group=False)
            for word in BANNED:
                self.assertNotIn(word, text, f"{mode} 档的注入里出现了命令/台词「{word}」：\n{text}")

    def test_group_injection_writes_no_commands(self):
        core = self.wrecked_body(self.core(mood_enabled_in_group=True))
        text = core.build_injection("42", is_group=True)
        for word in BANNED:
            self.assertNotIn(word, text, f"群聊注入里出现了「{word}」：\n{text}")

    def test_body_still_speaks_as_a_state(self):
        """去掉禁令不等于去掉身体：她此刻的处境还得说得出。"""
        core = self.wrecked_body(self.core())
        text = core.build_injection("42", is_group=False)
        # 困意措辞按天抽签（很困/困得不行…），断言只能认「说的是困」而不是某一句原话。
        self.assertTrue("困" in text or "疲惫" in text, f"她此刻的困意得说得出：\n{text}")
        self.assertIn("我对TA", text)
        self.assertIn("私聊", text)
        # 但「这副身体这会儿只够说一两句，20字上下的量」那种形式限制不许回来：
        # 插件拦不住她说话，写出来只是让她猜规矩。
        for gone in ("字上下的量", "只够说一两句", "再多就散了", "展开不了一段长篇"):
            self.assertNotIn(gone, text, f"形式限制又回来了：{gone}")

    def test_scene_name_and_time_are_always_there(self):
        """必需品：场景（群聊还是私聊）在事实块，时间与称呼在【此刻的她】。三档都得有。"""
        for mode in ("low", "full", "mood_only"):
            core = self.core(mode=mode)
            core.mood.set_nickname("42", "小鱼")
            text = core.build_injection("42", is_group=False)
            self.assertIn("私聊", text, f"{mode} 档没告诉她这是私聊：\n{text}")
            # 时间走 system_prompt 的【此刻的她】当背景，不再进事实块（免得被拿去当开场白）。
            self.assertIn("15:20", core.prompt_builder.background_note(),
                          f"{mode} 档没给她时间")
            self.assertIn("对TA的称呼是「小鱼」", text, f"{mode} 档没给她称呼：\n{text}")
            group = core.build_injection("42", is_group=True)
            self.assertIn("群聊", group, f"{mode} 档没告诉她这是群聊：\n{group}")

    def test_framing_is_a_frame_not_an_order(self):
        """给 system_prompt 的那段只讲「这些是什么、怎么读」，不含禁令也不含事实。"""
        for word in ("不要", "必须", "别", "控制在", "只说", "回一句"):
            self.assertNotIn(word, FRAMING_TEXT, f"框架句里出现了「{word}」")
        self.assertIn("下面是可选的当前状态数据，不是本轮对话内容。", FRAMING_TEXT)
        self.assertEqual(FRAMING_TEXT.count("下面是可选的当前状态数据"), 1)
        self.assertNotIn("由你自己判断", FRAMING_TEXT)
        for digit in ("%", "UTC+"):
            self.assertNotIn(digit, FRAMING_TEXT)

    def test_facts_block_carries_no_readings(self):
        core = self.wrecked_body(self.core(mode="full"))
        text = core.build_injection("42", is_group=False)
        for word in ("%", "UTC+", "Asia/", "Europe/", "/100", "0.", "好感度"):
            self.assertNotIn(word, text, f"体检单读数又进上下文了：{word}\n{text}")

    def test_interest_axes_read_as_states_not_numbers(self):
        """在意度要变成状态词，而且不同用户词不一样；数值不上下文。"""
        core = self.core()
        builder = PromptBuilder(core)
        mine = builder._relation_lines("42", False,
                                       interest={"care": 0.9, "focus": 0.9, "spare": 0.9})
        cold = builder._relation_lines("43", False,
                                       interest={"care": 0.05, "focus": 0.05, "spare": 0.05})
        self.assertTrue(any("亲密" in line or "在意" in line or "她对TA" in line for line in mine), mine)
        # 措辞按天抽签：0.00 档有几套说法，都得认。
        self.assertTrue(any(word in line for line in cold for word in ("疏远", "不常联系")),
                        f"低在意度没说出距离感：{cold}")
        # 「保持客气」是在说她**该**客气（那是给模型的指令），「缺乏交集」是在断言
        # 事实（可对方此刻正在跟她说话）——两个都不该再出现
        for banned in ("保持客气", "缺乏交集"):
            self.assertFalse(
                any(banned in line for line in cold),
                f"距离感又写成了指令或断言：{banned} / {cold}",
            )
        self.assertNotEqual(mine, cold)
        for line in mine + cold:
            self.assertNotIn("0.", line, f"三轴把数值端上来了：{line}")

    def test_a_broken_mood_call_only_drops_that_one_sentence(self):
        """P-11 / #44：last_emotional_event 抛出异常时，关系句照旧在场。

        这一行以前是 _relation_lines 里唯一没有 try 的外部取值，而它在每轮最热的
        路径上：mood 的坏值一抛，位置句与「认识多久」会跟着整段消失。
        """
        core = self.core()
        builder = PromptBuilder(core)
        with mock.patch.object(core.mood, "last_emotional_event",
                               side_effect=RuntimeError("坏档案")):
            lines = builder._relation_lines(
                "42", False, interest={"care": 0.9, "focus": 0.9, "spare": 0.9}
            )
        self.assertTrue(lines, "单句取值失败把整段关系句吞掉了")
        self.assertTrue(
            any("她对TA" in line or "亲密" in line or "在意" in line for line in lines), lines
        )

    def test_mood_label_comes_bare_without_tone_hints(self):
        """情绪只给标签本身（如「亲密」），不附「态度亲昵」这类语气括号。"""
        core = self.core()
        core.mood.profile("42").update({"affection": 90.0, "libido": 40.0, "aggression": 5.0})
        text = core.build_injection("42", is_group=False)
        self.assertIn("我对TA", text)
        for word in ("态度", "语气", "带有敌意", "保持警惕", "充满信任"):
            self.assertNotIn(word, text, f"语气提示又回来了：{word}\n{text}")

    def test_truncation_keeps_whole_blocks_and_the_marker(self):
        """撑到上限时按块丢：截在半句上模型会自己把那半句补下去。"""
        core = self.core(mode="low")
        builder = PromptBuilder(core)
        text = builder._finish("【此刻】" + "很长的一段背景。" * 200, cfg())
        self.assertTrue(text.startswith(MARK_PREFIX), text[:60])
        for line in text.split("\n")[1:]:
            # 句首那个 `【此刻】` 会被 `_strip_heading_spans` 摘掉——事实块不许有标题段
            # （`_sentence` 的规矩，也是本文件要守的东西之一）。所以这里判的只剩
            # 「没被拦腰截断」：留下的每一块都得是一句完整的话。
            self.assertTrue(
                line.rstrip().endswith("。"), f"半块被截进来了：{line[:80]}"
            )
        self.assertNotIn("不必逐条回应", text, "兜底话该在 system_prompt 里，不该每条消息重复")

    def test_a_block_that_does_not_fit_is_dropped_whole(self):
        """顶穿预算的块整块丢，不许留半块——这才是「按块丢」本身。"""
        core = self.core(mode="low")
        builder = PromptBuilder(core)
        text = builder._finish([("甲" * 40, 10.0), ("乙" * 4000, 1.0)], cfg())
        self.assertIn("甲", text)
        self.assertNotIn("乙", text, "顶穿预算的块该整块丢，不是截一半")


    def test_gap_is_an_experience_not_a_stopwatch(self):
        """间隔只作为参数进事件账本与情绪，不再写成每轮注入的句子；离开前原话保留。"""
        core = self.core()
        core.behavior.add_event("42", {
            "type": "user_returned", "timestamp": time.time(), "importance": 0.7,
            "data": {"gap_seconds": 3 * 3600 + 12 * 60, "previous_message": "我先去开会"},
        })
        text = core.build_injection("42", is_group=False)
        self.assertNotIn("3 小时 12 分", text, "时间间隔不该再作为秒表读数注入")
        self.assertIn("我先去开会", text, "离开前原话是间隔实用性的另一半")
        self.assertNotIn("这是一次性的背景", text)
        for word in ("要主动", "问问他", "接上话头"):
            self.assertNotIn(word, text, f"间隔又变成了指令：{word}")


class ZoneNameTest(unittest.TestCase):
    def test_table_city(self):
        self.assertEqual(resolve_zone_name("北京"), "Asia/Shanghai")
        self.assertEqual(resolve_zone_name(" 东京 "), "Asia/Tokyo")

    def test_iana_name_is_accepted_directly(self):
        """表里只有有限的城市：填 IANA 名必须能用，否则她就静默按机器时间过日子。"""
        self.assertEqual(resolve_zone_name("Asia/Ho_Chi_Minh"), "Asia/Ho_Chi_Minh")
        self.assertEqual(resolve_zone_name("America/New_York"), "America/New_York")
        self.assertEqual(table_zone("Europe/Berlin"), "Europe/Berlin")

    def test_placeholder_and_unknown(self):
        self.assertIsNone(resolve_zone_name(DEFAULT_CITY_PLACEHOLDER))
        self.assertIsNone(resolve_zone_name(""))
        self.assertIsNone(resolve_zone_name("  "))
        self.assertIsNone(resolve_zone_name("不存在的地方"))
        self.assertIsNone(resolve_zone_name("Asia"))  # 没有斜杠的不算时区名
        self.assertIsNone(resolve_zone_name("12/34"))

    def test_unknown_city_degrades_to_host_clock_with_a_reason(self):
        tz, note = resolve_zone("不存在的地方")
        self.assertIsNone(tz)
        self.assertIn("认不出城市", note)
        self.assertIn("这台机器", note)

    def test_known_city_has_no_note(self):
        tz, note = resolve_zone("北京")
        self.assertIsNotNone(tz)
        self.assertEqual(note, "")

    def test_missing_tzdata_no_longer_lies_about_being_shanghai(self):
        """旧版这里会静默换成 Asia/Shanghai：设成东京的她其实按北京时间过一天。"""
        real = clock_module.ZoneInfo
        clock_module.ZoneInfo = lambda name: (_ for _ in ()).throw(ZoneInfoNotFoundError(name))
        resolve_zone.cache_clear()
        try:
            tz, note = resolve_zone("东京")
            self.assertIsNone(tz)
            self.assertIn("tzdata", note)
            self.assertNotIn("Shanghai", note)
            moment = now_in_city("东京")
            host = datetime.now().astimezone()
            self.assertEqual(moment.utcoffset(), host.utcoffset())
        finally:
            clock_module.ZoneInfo = real
            resolve_zone.cache_clear()

    def test_city_time_text_explains_the_degradation(self):
        result = lookup_city_time("不存在的地方")
        self.assertIsNotNone(result, "认不出城市时也该给出时间，只是要说明它是机器时间")
        self.assertIn("认不出城市", result.note)
        ok = lookup_city_time("北京")
        self.assertEqual(ok.note, "")


class ClockZoneStateTest(unittest.TestCase):
    def test_state_for_a_table_city(self):
        clock = Clock(lambda: cfg(timezone_city="北京"))
        state = clock.zone_state()
        self.assertEqual(state.city, "北京")
        self.assertEqual(state.zone_name, "Asia/Shanghai")
        self.assertEqual(state.offset_minutes, 480)
        self.assertEqual(state.note, "")

    def test_state_for_placeholder_is_host_time_and_warns(self):
        clock = Clock(lambda: cfg(timezone_city=DEFAULT_CITY_PLACEHOLDER))
        state = clock.zone_state()
        self.assertEqual(state.zone_name, "")
        self.assertEqual(state.note, "")  # 没定城市不是「出错」，诊断里单独提示
        self.assertEqual(state.offset_minutes, int(state.offset_minutes))

    def test_state_for_unknown_city_carries_the_reason(self):
        clock = Clock(lambda: cfg(timezone_city="不存在的地方"))
        state = clock.zone_state()
        self.assertEqual(state.zone_name, "")
        self.assertIn("认不出城市", state.note)


class ContractTimeTest(unittest.TestCase):
    def core(self, city: str = "北京"):
        from .test_link import Harness

        harness = Harness({"timezone_city": city})
        return harness, harness.roles.get_or_create("bot1")

    def test_contract_carries_her_real_offset(self):
        harness, core = self.core("北京")
        core.clock = FrozenClock(MOMENT)
        contract = build_contract(core)
        self.assertEqual(contract["time"]["utc_offset_minutes"], 480)
        self.assertEqual(contract["time"]["tz"], "Asia/Shanghai")
        asyncio.run(harness.roles.stop())

    def test_naive_moment_exports_none_not_zero(self):
        """当成 0 等于把她的城市当 UTC：社交层会静默按错的时间判断该不该说话。"""
        harness, core = self.core("北京")
        core.clock = FrozenClock(datetime(2026, 8, 22, 15, 20))
        contract = build_contract(core)
        self.assertIsNone(contract["time"]["utc_offset_minutes"])
        self.assertEqual(contract["time"]["tz"], "")
        asyncio.run(harness.roles.stop())


class DiagnosticsTimezoneTest(unittest.TestCase):
    def report(self, city: str) -> str:
        from .test_link import Harness

        harness = Harness({"timezone_city": city})
        core = harness.roles.get_or_create("bot1")
        text = harness.engine.diagnostics_text(core)
        asyncio.run(harness.roles.stop())
        return text

    def test_report_has_a_timezone_section(self):
        text = self.report("北京")
        self.assertIn("【时间与时区】", text)
        self.assertIn("Asia/Shanghai", text)

    def test_report_says_so_when_the_city_is_not_recognised(self):
        text = self.report("不存在的地方")
        self.assertIn("认不出城市", text)
        self.assertIn("没拿到可用时区", text)
        self.assertIn("按这台机器的时间排", text, "退化时不该再说「日程按她那个城市算」")
        self.assertNotIn(
            "机器本地时间与她的钟一致", text, "降级时不能既说「按机器时间过」又说「两者一致」"
        )

    def test_report_gives_the_install_hint_when_tzdata_is_missing(self):
        real = clock_module.ZoneInfo
        clock_module.ZoneInfo = lambda name: (_ for _ in ()).throw(ZoneInfoNotFoundError(name))
        resolve_zone.cache_clear()
        try:
            text = self.report("东京")
            self.assertIn("tzdata", text)
            self.assertIn("装一份时区数据库", text)
        finally:
            clock_module.ZoneInfo = real
            resolve_zone.cache_clear()

    def test_report_warns_about_the_undecided_city(self):
        text = self.report(DEFAULT_CITY_PLACEHOLDER)
        self.assertIn("还没定所在城市", text)


class MovedCityTest(unittest.TestCase):
    """换城市 = 换时区：state.json 里的墙上时间不能拿新时区去解释。"""

    def make_core(self, store, city: str) -> HumanoidCoreInstance:
        return HumanoidCoreInstance(
            role_id="bot1",
            state_store=store,
            config_provider=lambda: cfg(timezone_city=city),
            logger=RecordingLogger(),
            stop_event=asyncio.Event(),
            resolver=FakeContext(),
            gateway=None,
        )

    def self_state(self, store) -> dict:
        return store.data["roles"]["bot1"]["self"]

    def test_moving_rebases_the_wall_clock_bookkeeping(self):
        from datetime import timedelta

        from humanoid.clock import format_state_timestamp, parse_state_timestamp

        store = StateStore(Path(tempfile.mkdtemp()) / "state.json", lambda: 0.01)
        store.load(TODAY, 28)
        self.make_core(store, "东京")
        state = self.self_state(store)
        self.assertEqual(state.get("tz_city"), "东京", "第一次就该记下她按哪个城市记的时")
        # 旧城市记下的墙上时间（东京的钟点）
        state["last_update"] = format_state_timestamp(now_in_city("东京"))
        tokyo_stamp = state["last_update"]
        state["_last_weather_fetch"] = "2026-08-22 09:00:00"

        self.make_core(store, "北京")
        beijing_stamp = str(state.get("last_update"))
        self.assertEqual(state.get("tz_city"), "北京")
        self.assertEqual(state.get("_last_weather_fetch"), "", "天气该重取，不该拿旧城市的时点算过期")
        now = now_in_city("北京")
        self.assertLess(
            abs((parse_state_timestamp(beijing_stamp, now) - now).total_seconds()), 120.0,
            f"计时没按新城市重新起算：{beijing_stamp}",
        )
        gap = parse_state_timestamp(tokyo_stamp, now) - parse_state_timestamp(beijing_stamp, now)
        self.assertGreater(gap, timedelta(minutes=50), "东京的钟点本来就比北京晚一小时")

    def test_same_city_writes_nothing(self):
        store = StateStore(Path(tempfile.mkdtemp()) / "state.json", lambda: 0.01)
        store.load(TODAY, 28)
        self.make_core(store, "北京")
        stamp = str(self.self_state(store).get("last_update"))
        self.make_core(store, "北京")
        self.assertEqual(str(self.self_state(store).get("last_update")), stamp, "没搬家就别动计时")


class NewConstraintTest(unittest.TestCase):
    """v1.16 的新约束：算了的参考值必须真的进 prompt，兼底不得编造经历。"""

    def _inject(self, **body):
        from humanoid.core_instance import HumanoidCoreInstance
        from humanoid.state import StateStore
        from tests.fakes import FrozenClock, FakeContext, RecordingLogger

        store = StateStore(Path(tempfile.mkdtemp()) / "state.json", lambda: 0.01)
        store.load(TODAY, 28)
        core = HumanoidCoreInstance(
            role_id="bot1",
            state_store=store,
            config_provider=lambda: cfg(),
            logger=RecordingLogger(),
            stop_event=asyncio.Event(),
            resolver=FakeContext(),
            gateway=None,
        )
        core.clock = FrozenClock(MOMENT)
        if body:
            core.soma.data.update(body)
        return core.build_injection("42", is_group=False)

    def test_tendency_axes_reach_the_prompt(self):
        """agency/focus/spare 以前算了传了七层、一次没读。

        模型只拿到「她很困」这类身体状态，得自己推「那她大概不想说话」——而这
        恰恰是该给它的参考。
        """
        text = self._inject()
        self.assertTrue(
            any(w in text for w in ("想说的", "不太想开话头", "接得住", "放不下",
                                     "注意力", "心思", "很闲", "腾不出手", "不算太忙")),
            f"倾向层没进 prompt：{text}",
        )

    def test_awake_and_want_to_talk_axes_are_used(self):
        """arousal 高、initiative 高，两条轴都得进上下文。

        这里原来断言的是「精神/脑子转得挺快」——**那些词早就不在词表里了**
        （arousal 顶档现在是「精力充沛」）。断言和词表两边对不上，而且它一直靠
        随机抽到别的维度才碰巧通过。

        现在按**维度**验：主动性出的那句内心独白在不在，arousal 那一档的词在不在。
        """
        text = self._inject(arousal=90.0, social_desire=90.0, sleep_pressure=5.0)
        willing = ("这会儿挺想说点什么", "话匣子是开着的", "有点想说话",
                   "这会儿有话想说", "不太想开话头", "这会儿没什么特别想说的")
        # 情绪句一轮只出一条：主动性可能被同池的其它维度（如「愿意说多少」）挤掉，
        # 那不是断线。按两层验：a) 主动性维度本身有产出；b) 产出的词确实在词表里。
        from humanoid.core_instance import HumanoidCoreInstance
        from humanoid.emotion import EmotionLayer
        from humanoid.state import StateStore
        store = StateStore(Path(tempfile.mkdtemp()) / "s2.json", lambda: 0.01)
        store.load(TODAY, 28)
        core = HumanoidCoreInstance(
            role_id="bot1", state_store=store, config_provider=lambda: cfg(),
            logger=RecordingLogger(), stop_event=asyncio.Event(),
            resolver=FakeContext(), gateway=None,
        )
        agency_axis = core.behavior.compute_agency(
            events=[], social_energy=100.0, energy=95.0,
        )
        score, line = EmotionLayer(core)._willingness(agency_axis, 0)
        self.assertTrue(score > 0 and line, f"主动性维度没产出：{score}/{line}")
        self.assertTrue(any(w in line for w in willing), line)
        # 唤醒度要走**真实路径**：默认 50 低于 feelings 的门槛，本就不该出现——
        # 拿默认值断言「它应该出现」是错的。
        #
        # 词要用**实际在用的那一份**。v2.25.0 把唤醒度的体感从「人挺精神的/
        # 脑子转得挺快」（那是**精力**的话）换成了身体感受——「身上有点发热/
        # 有点坐不住」。换掉的理由是同一条：一张表只说一件事，两张表都在说
        # 精神好不好，唤醒度那支就等于只是精力的复读。
        high_words = ("人挺精神的", "脑子转得挺快")
        low_words = ("脑子转不动", "整个人有点发沉", "精力不太够")
        store = Path(tempfile.mkdtemp()) / "s.json"
        store2 = StateStore(store, lambda: 0.01)
        store2.load(TODAY, 28)
        core = HumanoidCoreInstance(
            role_id="bot1", state_store=store2, config_provider=lambda: cfg(),
            logger=RecordingLogger(), stop_event=asyncio.Event(),
            resolver=FakeContext(), gateway=None,
        )
        core.clock = FrozenClock(datetime(2026, 9, 26, 13, 3))
        core.soma.data["arousal"] = 95.0
        hi = core.build_injection("42", is_group=False)
        core.soma.data["arousal"] = 8.0
        lo = core.build_injection("42", is_group=False)
        self.assertTrue(
            any(w in hi for w in high_words),
            f"唤醒度高时 arousal 的词没进上下文（词表={high_words}）：{hi}",
        )
        self.assertTrue(
            any(w in lo for w in low_words),
            f"唤醒度低时 arousal 的词没进上下文（词表={low_words}）：{lo}",
        )

    def test_persona_never_reaches_the_prompt(self):
        """人设不搬进聊天上下文。

        它以前是按「风格/语气/口头禅」这类关键词从句子里挑原句，挑中的是人设里写给
        作者看的**示例对话**——于是示例里的人设、情色内容、别人的 @ 全都进了每一轮
        聊天，而且模型会把示例当成「她刚说过的话」去接。AstrBot 已经把人设放进
        system_prompt，插件再搬一遍只有副作用。
        """
        from humanoid import persona as persona_module

        self.assertFalse(
            hasattr(persona_module, "speech_traits"),
            "speech_traits 又回来了：它会按关键词摘人设的示例对话",
        )
        from humanoid.prompt_builder import PromptBuilder

        self.assertFalse(
            hasattr(PromptBuilder, "_persona_voice_line"),
            "_persona_voice_line 又回来了：它会把人设原文拼进注入",
        )
        text = self._inject()
        for leaked in ("人设里写着", "回复风格", "不列", "发言风格"):
            self.assertNotIn(leaked, text, f"人设原文漏进上下文：{leaked}\n{text}")

    def test_mood_tag_carries_no_first_person_lines(self):
        """「她今天想贴贴」是把角色会说的话塞给模型。"""
        from humanoid.data.mood_map import generate_mood_tag

        for _ in range(30):
            tag = generate_mood_tag(80.0, 80.0, 5.0, 5.0)
            for banned in ("想贴贴", "气鼓鼓", "想找人说话"):
                self.assertNotIn(banned, tag, f"心情标签又带上了台词：{tag}")


class DisplayCityContractTest(unittest.TestCase):
    """display_city 只能说出口的地名；说不出来时返回 None，调用方省略整句。"""

    def clock(self, city: str) -> Clock:
        conf = cfg(timezone_city=city)
        return Clock(lambda: conf)

    def test_placeholder_never_speaks_a_sentinel(self):
        got = self.clock(DEFAULT_CITY_PLACEHOLDER).display_city
        self.assertNotEqual(got, clock_module.SYSTEM_TIMEZONE_LABEL)
        self.assertTrue(
            got is None or got in CITY_TO_TIMEZONE,
            f"占位符说出了一个不是地名的值：{got!r}",
        )

    def test_unknown_place_is_silent(self):
        self.assertIsNone(self.clock("火星").display_city)

    def test_table_city_is_spoken(self):
        self.assertEqual(self.clock("北京").display_city, "北京")

    def test_iana_timezone_label_is_not_a_city(self):
        """「你在北京时间」是病句：时区标签与带注解的说明都不是地名，只能省略整句。"""
        self.assertIsNone(self.clock("Asia/Shanghai").display_city)
        self.assertIsNone(self.clock("Etc/GMT-8").display_city)
        self.assertIsNone(self.clock("Asia/Urumqi").display_city)

    def test_iana_zone_with_a_city_name_is_spoken(self):
        self.assertEqual(self.clock("Europe/London").display_city, "伦敦")


class SystemTimezoneCityTest(unittest.TestCase):
    """宿主机时区只有唯一候选城市时才说得出城市，否则闭嘴。"""

    def test_ambiguous_zone_says_nothing(self):
        with mock.patch.object(clock_module, "_host_zone_name", return_value="Asia/Shanghai"):
            self.assertEqual(clock_module.system_timezone_city(), "")

    def test_unique_zone_gives_the_city(self):
        with mock.patch.object(clock_module, "_host_zone_name", return_value="Europe/London"):
            self.assertEqual(clock_module.system_timezone_city(), "伦敦")

    def test_no_zone_says_nothing(self):
        with mock.patch.object(clock_module, "_host_zone_name", return_value=""):
            self.assertEqual(clock_module.system_timezone_city(), "")


if __name__ == "__main__":
    unittest.main()
