"""日程：滚动分段生成、概率决策、跨夜结转、退避与单飞、时段规范化。"""

from __future__ import annotations

import asyncio
import gc
import json
import tempfile
import time
import unittest
import warnings
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from pathlib import Path

from humanoid.clock import Clock
from humanoid.config import HumanoidConfig
from humanoid.persona import Persona
from humanoid.jsonx import extract_json_array, extract_json_object
from humanoid.llm import CallGate, LLMGateway, ProviderResolver
from humanoid.llm import LLMResult, OUTCOME_GATED
from humanoid.services.schedule import (
    SOURCE_LLM,
    SOURCE_TEMPLATE,
    SEGMENT_AWAKE_MIN_MINUTES,
    SEGMENT_MIN_MINUTES,
    ScheduleService,
    _segment_minutes,
    dynamic_segment,
    parse_segment,
    segment_prompt,
)
from humanoid.slots import (
    DAY_MINUTES,
    coverage_is_complete,
    find_slot,
    format_time,
    parse_time,
    sleep_window_minutes,
)
from .slot_fixtures import normalize_slots
from humanoid.state import StateStore

from .fakes import FakeClock, FakeContext, FakeProvider, FrozenClock, RecordingLogger, ScopeStore

TZ = ZoneInfo("Asia/Shanghai")
FIXED_TODAY = "2026-08-22"
FIXED_MOMENT = datetime(2026, 8, 22, 9, 0, tzinfo=TZ)


async def _test_persona():
    return Persona(name="她", prompt="她过着普通的日常生活。", source="test")


def cfg(**overrides) -> HumanoidConfig:
    # 保留旧配置默认值；当前稳定段行为不再由该概率控制。
    # 质量闸在 3.1.0 起默认关（实测误判多于拦下的真编造）；本文件的用例大多是在测
    # 「生成 + 审查」这条链路本身，所以显式打开，别让默认值变化把被测对象改掉。
    return HumanoidConfig.from_raw(
        {"timezone_city": "北京", "schedule_change_chance": 0,
         "schedule_free_planning": False,
         **overrides})


def today() -> str:
    """与状态文件同一天：调度服务靠日期比较判断跨天，测试里两边必须一致。"""
    return FIXED_TODAY


def seg_reply(event="去超市买菜", minutes=85, **extra) -> str:
    payload = {
        "continue": False,
        "event": event,
        "location": "超市",
        "emotion": "随性",
        "energy_rate": -0.05,
        "minutes": minutes,
    }
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def continue_reply(minutes=60) -> str:
    return json.dumps({"continue": True, "minutes": minutes}, ensure_ascii=False)


class SlotNormalizeTest(unittest.TestCase):
    def test_parse_and_format_roundtrip(self):
        self.assertEqual(parse_time("07:30"), 450)
        self.assertEqual(parse_time("24:00"), DAY_MINUTES)
        self.assertEqual(parse_time("7:5"), 425)
        self.assertEqual(parse_time("07：30"), 450)  # 全角冒号
        self.assertIsNone(parse_time("abc"))
        self.assertIsNone(parse_time("25:00"))
        self.assertIsNone(parse_time("07:99"))
        self.assertEqual(format_time(DAY_MINUTES), "24:00")
        self.assertEqual(format_time(0), "00:00")

    def test_drops_non_mapping_entries(self):
        raw = ["junk", 42, None, {"start": "00:00", "end": "24:00", "event": "宅家"}]
        slots = normalize_slots(raw)
        self.assertEqual(len(slots), 1)
        self.assertTrue(coverage_is_complete(slots))

    def test_splits_crossing_and_drops_zero_length(self):
        """end < start 是「跨午夜」，不是坏数据：拆两段，别整条丢掉（审核 状态10）。"""
        raw = [
            {"start": "23:00", "end": "07:00", "event": "睡觉"},
            {"start": "11:00", "end": "11:00", "event": "零长"},
        ]
        slots = normalize_slots(raw)
        self.assertTrue(coverage_is_complete(slots))
        self.assertEqual(
            [(s["start"], s["end"], s["event"]) for s in slots],
            [("00:00", "07:00", "睡觉"), ("07:00", "23:00", "自由活动/休息"),
             ("23:00", "24:00", "睡觉")],
        )
        self.assertEqual(sleep_window_minutes(slots), (23 * 60, 7 * 60))

    def test_sorts_unordered_input(self):
        raw = [
            {"start": "12:00", "end": "24:00", "event": "下半天"},
            {"start": "00:00", "end": "12:00", "event": "上半天"},
        ]
        slots = normalize_slots(raw)
        self.assertEqual([s["event"] for s in slots], ["上半天", "下半天"])
        self.assertTrue(coverage_is_complete(slots))

    def test_trims_overlaps(self):
        raw = [
            {"start": "00:00", "end": "13:00", "event": "A"},
            {"start": "12:00", "end": "24:00", "event": "B"},
        ]
        slots = normalize_slots(raw)
        self.assertTrue(coverage_is_complete(slots))
        self.assertEqual(slots[0]["end"], "13:00")
        self.assertEqual(slots[1]["start"], "13:00")

    def test_fills_leading_middle_trailing_gaps(self):
        raw = [
            {"start": "08:00", "end": "09:00", "event": "早"},
            {"start": "20:00", "end": "21:00", "event": "晚"},
        ]
        slots = normalize_slots(raw)
        self.assertTrue(coverage_is_complete(slots))
        self.assertEqual(slots[0]["start"], "00:00")
        self.assertEqual(slots[-1]["end"], "24:00")

    def test_clamps_energy_rate(self):
        raw = [
            {"start": "00:00", "end": "12:00", "event": "A", "energy_rate": 9.0},
            {"start": "12:00", "end": "24:00", "event": "B", "energy_rate": "-9"},
        ]
        slots = normalize_slots(raw)
        self.assertEqual(slots[0]["energy_rate"], 0.3)
        self.assertEqual(slots[1]["energy_rate"], -0.3)

    def test_bad_energy_rate_becomes_zero(self):
        raw = [{"start": "00:00", "end": "24:00", "event": "A", "energy_rate": "很高"}]
        self.assertEqual(normalize_slots(raw)[0]["energy_rate"], 0.0)

    def test_caps_slot_count_by_merging(self):
        raw = [
            {"start": format_time(i * 15), "end": format_time((i + 1) * 15), "event": f"块{i}", "energy_rate": 0.1}
            for i in range(96)
        ]
        slots = normalize_slots(raw, max_slots=16)
        self.assertLessEqual(len(slots), 16)
        self.assertTrue(coverage_is_complete(slots))

    def test_aligns_to_granularity(self):
        raw = [
            {"start": "00:00", "end": "07:33", "event": "睡"},
            {"start": "07:33", "end": "24:00", "event": "醒"},
        ]
        slots = normalize_slots(raw, align_minutes=15)
        self.assertTrue(coverage_is_complete(slots))
        for slot in slots:
            for key in ("start", "end"):
                self.assertEqual(parse_time(slot[key]) % 15, 0, slot)

    def test_returns_none_for_hopeless_input(self):
        self.assertIsNone(normalize_slots([]))
        self.assertIsNone(normalize_slots(None))
        self.assertIsNone(normalize_slots("[]"))
        self.assertIsNone(normalize_slots([{"start": "x", "end": "y"}]))

    def test_find_slot_is_half_open(self):
        slots = normalize_slots(
            [{"start": "00:00", "end": "08:00", "event": "A"}, {"start": "08:00", "end": "24:00", "event": "B"}]
        )
        self.assertEqual(find_slot(slots, 0)["event"], "A")
        self.assertEqual(find_slot(slots, 479)["event"], "A")
        self.assertEqual(find_slot(slots, 480)["event"], "B")
        self.assertEqual(find_slot(slots, DAY_MINUTES)["event"], "B")


class JsonExtractionTest(unittest.TestCase):
    def test_plain_array(self):
        self.assertEqual(extract_json_array('[1, 2]'), [1, 2])

    def test_fenced_array(self):
        raw = "这是你要的日程：\n```json\n[{\"a\": 1}]\n```\n希望有帮助"
        self.assertEqual(extract_json_array(raw), [{"a": 1}])

    def test_array_with_brackets_inside_strings(self):
        raw = '前言 [{"event": "看剧 [第2季]", "n": 1}] 后记'
        parsed = extract_json_array(raw)
        self.assertEqual(parsed, [{"event": "看剧 [第2季]", "n": 1}])

    def test_array_wrapped_in_object(self):
        raw = '{"schedule": [{"event": "睡"}]}'
        self.assertEqual(extract_json_array(raw), [{"event": "睡"}])

    def test_no_array(self):
        self.assertIsNone(extract_json_array("对不起，我做不到"))
        self.assertIsNone(extract_json_array(""))

    def test_object_extraction(self):
        raw = '好的：{"affection_delta": 1.5, "note": "含 } 的文本"}'
        self.assertEqual(
            extract_json_object(raw), {"affection_delta": 1.5, "note": "含 } 的文本"}
        )

    def test_object_none(self):
        self.assertIsNone(extract_json_object("没有对象"))


class SegmentParseTest(unittest.TestCase):
    """模型返回的这一段怎么规范化：minutes/end 两种写法、continue、跨夜、钳制。"""

    def test_minutes_reply(self):
        slot = parse_segment(
            {"event": "改海报", "minutes": 85, "location": "公司", "energy_rate": -0.1},
            now_minute=9 * 60,
            step=15,
        )
        self.assertEqual(slot["start"], "09:00")
        self.assertEqual(slot["end"], "10:25")
        self.assertEqual(slot["event"], "改海报")

    def test_start_never_rounds_into_the_future(self):
        """20:40 决定的一段，起点必须罩得住现在：向下对齐，不能四舍五入到 20:45。"""
        slot = parse_segment({"event": "看剧", "minutes": 45}, now_minute=20 * 60 + 40, step=15)
        self.assertEqual(slot["start"], "20:30")
        self.assertLess(parse_time(slot["start"]), 20 * 60 + 41)

    def test_end_style_reply(self):
        slot = parse_segment({"event": "开会", "end": "11:30"}, now_minute=10 * 60, step=15)
        self.assertEqual(slot["start"], "10:00")
        self.assertEqual(slot["end"], "11:30")

    def test_continue_reuses_previous_event(self):
        prev = {"event": "改海报", "location": "公司", "emotion": "专注", "energy_rate": -0.1}
        slot = parse_segment({"continue": True, "minutes": 60}, now_minute=10 * 60, step=15, prev=prev)
        self.assertEqual(slot["event"], "改海报")
        self.assertEqual(slot["location"], "公司")
        self.assertEqual(slot["energy_rate"], -0.1)

    def test_continue_without_previous_is_rejected(self):
        self.assertIsNone(parse_segment({"continue": True, "minutes": 60}, now_minute=600, step=15))

    def test_missing_event_is_rejected(self):
        self.assertIsNone(parse_segment({"minutes": 60}, now_minute=600, step=15))
        self.assertIsNone(parse_segment("我没办法决定", now_minute=600, step=15))

    def test_missing_duration_falls_back_to_default(self):
        slot = parse_segment({"event": "发呆"}, now_minute=600, step=15)
        self.assertEqual(parse_time(slot["end"]) - parse_time(slot["start"]), 60)

    def test_awake_duration_is_capped(self):
        slot = parse_segment({"event": "自由活动", "minutes": 9999}, now_minute=600, step=15)
        self.assertEqual(parse_time(slot["end"]), parse_time("10:00") + 180)

    def test_sleep_can_cross_midnight(self):
        """23:00 决定睡到明天 07:00：今天截到 24:00，剩下的进 carry_end。"""
        slot = parse_segment(
            {"event": "睡觉", "end": "07:00", "location": "卧室", "energy_rate": 0.15},
            now_minute=23 * 60,
            step=15,
        )
        self.assertEqual(slot["start"], "23:00")
        self.assertEqual(slot["end"], "24:00")
        self.assertEqual(slot["carry_end"], "07:00")

    def test_sleep_minutes_over_eight_hours(self):
        slot = parse_segment({"event": "睡眠", "minutes": 480}, now_minute=23 * 60, step=15)
        self.assertEqual(slot["end"], "24:00")
        self.assertEqual(slot["carry_end"], "07:00")

    def test_sleep_capped_at_twelve_hours(self):
        slot = parse_segment({"event": "睡眠", "minutes": 9999}, now_minute=12 * 60, step=15)
        self.assertEqual(parse_time(slot["end"]), 12 * 60 + 720)

    def test_min_duration_floor(self):
        """清醒段下限为 5 分钟，活动时长独立于轮询粒度。"""
        slot = parse_segment({"event": "倒杯水", "minutes": 3}, now_minute=600, step=15)
        self.assertEqual(
            parse_time(slot["end"]) - parse_time(slot["start"]), 5
        )

    def test_sleep_keeps_the_three_minute_floor(self):
        """睡段不受清醒下限影响：一小觉仍然可以是 3 分钟。"""
        slot = parse_segment({"event": "睡觉", "minutes": 1}, now_minute=600, step=15)
        self.assertEqual(
            parse_time(slot["end"]) - parse_time(slot["start"]), SEGMENT_MIN_MINUTES
        )

    def test_array_reply_picks_covering_slot(self):
        """模型偶尔包一层数组（旧版整表习惯）：取覆盖现在的那格当这一段。"""
        raw = [
            {"start": "00:00", "end": "08:00", "event": "睡眠", "energy_rate": 0.15},
            {"start": "08:00", "end": "18:00", "event": "工作", "energy_rate": -0.1},
            {"start": "18:00", "end": "24:00", "event": "休闲", "energy_rate": 0.05},
        ]
        slot = parse_segment(raw, now_minute=14 * 60, step=15)
        self.assertEqual(slot["event"], "工作")
        self.assertEqual(slot["end"], "17:00", "清醒段超长要被钳到 3 小时（14:00 起算）")


class SegmentPromptTest(unittest.TestCase):
    def build(self, **kw) -> str:
        return segment_prompt(
            cfg(**kw),
            now_text="14:35",
            weekday="六",
            prev=kw.pop("prev", None),
            elapsed_minutes=kw.pop("elapsed_minutes", 0),
            history=kw.pop("history", None),
            is_night=kw.pop("is_night", False),
        )

    def test_asks_for_exactly_one_segment(self):
        prompt = self.build()
        self.assertIn("从现在开始的这一段", prompt)
        self.assertIn("只这一段", prompt)
        self.assertIn("之后的事到了时候会再决定", prompt)
        self.assertIn("只输出一个 JSON 对象", prompt)
        # 整表时代的痕迹不该回来
        self.assertNotIn("00:00 开始", prompt)
        self.assertNotIn("24:00 结束", prompt)
        self.assertNotIn("首尾相连", prompt)

    def test_prev_line_and_first_decision(self):
        prompt = self.build(
            prev={"event": "改第三季度的海报", "start": "13:20", "location": "公司"},
            elapsed_minutes=75,
        )
        self.assertIn("从 13:20 开始在做「改第三季度的海报」", prompt)
        self.assertIn("已经 75 分钟", prompt)
        first = self.build()
        self.assertIn("这是今天的第一次决定", first)

    def test_history_block(self):
        history = [
            {"start": "07:10", "end": "07:40", "event": "起床洗漱", "location": "家里"},
            {"start": "07:40", "end": "12:10", "event": "改海报", "location": "公司"},
        ]
        prompt = self.build(history=history)
        self.assertIn("已经过完的时段", prompt)
        self.assertIn("07:10-07:40 起床洗漱（家里）", prompt)

    def test_body_values_are_references(self):
        body = {
            "energy": 42.0,
            "hunger": 77.0,
            "sleep_pressure": 81.0,
            "sleep_debt": 3.5,
            "last_sleep_hours": 5.5,
        }
        prompt = segment_prompt(
            cfg(), now_text="14:35", weekday="六", body=body
        )
        self.assertIn("【她此刻的身体参考数值】", prompt)
        self.assertIn("不是必须满足的条件", prompt)
        self.assertIn("精力：42", prompt)
        self.assertIn("饥饿：77", prompt)
        self.assertIn("睡眠债：3.5 小时", prompt)
        self.assertIn("当前时间：14:35", prompt)

    def test_extra_is_a_reference_not_an_order(self):
        prompt = self.build(schedule_prompt_extra="偏爱户外")
        self.assertIn("偏爱户外", prompt)
        self.assertIn("仅供参考", prompt)
        self.assertNotIn("必须", prompt.split("【可选偏好】")[1].split("【怎么决定】")[0])

    def test_empty_extra_is_omitted(self):
        self.assertNotIn("可选偏好", self.build(schedule_prompt_extra=""))

    def test_night_line(self):
        self.assertIn("生物钟夜里", self.build(is_night=True))
        self.assertNotIn("生物钟夜里", self.build(is_night=False))

    def test_sleep_duration_is_allowed_to_span_midnight(self):
        prompt = self.build()
        self.assertIn("跨过半夜也没关系", prompt)


class DynamicSegmentNeutralFallbackTest(unittest.TestCase):
    def test_clock_fallback_meal_never_claims_cooking(self):
        """饭点兜底可以给「吃」，但不许替她编下厨。

        这条断言以前是反过来的（饭点不许出现吃），真机结果是日程里彻底没有「吃」
        这个动作，她只会说饿。现在饭点允许吃、饿到线必须吃，但事件名里不许出现
        煮/炒/煎/蒸/做饭这类要灶台的动作：她能吃速食，但她不是专业厨师。
        """
        cooking = ("煮", "炒", "煎", "蒸", "下厨", "做饭")
        for minute in (12 * 60, 19 * 60):
            slot = dynamic_segment(
                cfg(), {"hunger": 0.0}, now_minute=minute, step=15,
                seed=["bot", f"meal-{minute}"],
            )
            self.assertTrue(slot["status"])
            for word in cooking:
                self.assertNotIn(word, slot["event"])

        hungry = dynamic_segment(
            cfg(), {"hunger": 100.0}, now_minute=12 * 60, step=15,
            seed=["bot", "hungry"],
        )
        self.assertTrue(hungry["status"])
        self.assertTrue(any(w in hungry["event"] for w in ("吃", "速食")), hungry)

    def test_clock_fallback_offers_eating_across_seeds(self):
        """饿到线要给吃，饭点也要真的抽得出来，不能全被「歇着」占满。"""
        seen = set()
        for index in range(24):
            slot = dynamic_segment(
                cfg(), {"hunger": 0.0}, now_minute=12 * 60, step=15,
                seed=["bot", f"n{index}"],
            )
            seen.add(str(slot["event"]))
        self.assertTrue(
            any(("吃" in event) or ("餐" in event) for event in seen), seen
        )


class DynamicSegmentTest(unittest.TestCase):
    """模型不可用时的本地兜底：按身体与钟点现算，夜里睡到窗口结束。"""

    def test_night_sleep_runs_until_window_end_with_carry(self):
        cfg_night = cfg(night_start_hour=23, night_end_hour=7)
        slot = dynamic_segment(
            cfg_night, {"sleep_pressure": 80.0}, now_minute=23 * 60 + 30, step=15,
            seed=["bot", "2026-08-22"],
        )
        self.assertIn(slot["event"], ("睡一觉", "接着睡", "躺下睡"))
        self.assertEqual(slot["start"], "23:30")
        self.assertEqual(slot["end"], "24:00")
        self.assertEqual(slot["carry_end"], "07:00", "一觉跨午夜要结转到明天窗口结束")

    def test_after_midnight_sleep_until_window_end(self):
        cfg_night = cfg(night_start_hour=23, night_end_hour=7)
        slot = dynamic_segment(
            cfg_night, {"sleep_pressure": 80.0}, now_minute=2 * 60, step=15,
            seed=["bot", "2026-08-23"],
        )
        self.assertEqual(slot["start"], "02:00")
        self.assertEqual(slot["end"], "07:00")
        self.assertNotIn("carry_end", slot)

    def test_hunger_override(self):
        """饥饿越线要真的去吃，但**不编造她具体在吃什么**。

        这条以前断的是「事件必须是状态词（有点饿了 / 肚子空着）」，理由是身体读数
        只决定状态。真机结果是日程里从来没有「吃」这个动作，她只会反复说饿。现在
        事件必须是去吃东西，但仍然不写具体菜色、不写需要灶台的动作：速食、现成的
        都算吃，写死「煮碗面」等于替她决定了今天吃什么。
        """
        slot = dynamic_segment(
            cfg(), {"hunger": 92.0}, now_minute=15 * 60, step=15, seed=["bot", "d"],
        )
        self.assertTrue(any(w in slot["event"] for w in ("吃", "速食")), slot)
        for banned in ("煮", "炒", "煎", "下厨", "面", "饭团", "饺子", "粥"):
            self.assertNotIn(banned, slot["event"], f"又编起具体吃什么了：{slot['event']}")

    def test_night_awake_low_stays_low_stimulus(self):
        """夜里还醒着：给“还没什么困意”这类状态，地点不预设她已经在卧室。

        旧实现写死 location="卧室"（连带三条“在床上刷手机/半梦半醒/起来喝水”），
        那是替她写好了半夜在干什么。
        """
        slot = dynamic_segment(
            cfg(night_start_hour=23, night_end_hour=7),
            {"sleep_pressure": 40.0}, now_minute=1 * 60, step=15, seed=["bot", "d"],
        )
        self.assertTrue(any(w in slot["event"] for w in ("困意", "安静待着", "夜里醒着")), slot)
        for banned in ("手机", "半梦半醒", "喝水"):
            self.assertNotIn(banned, slot["event"], f"又编起具体事件了：{slot['event']}")

    def test_fallback_never_presets_an_identity(self):
        """兼容底不预设她是上班族还是学生。

        旧实现在上午/下午把地点写成“工位/书房/教室”，那等于凭空给她安一份工作。
        """
        for hour in range(24):
            for body in ({}, {"energy": 15.0}, {"hunger": 95.0}):
                slot = dynamic_segment(
                    cfg(), body, now_minute=hour * 60, step=15, seed=["bot", f"d{hour}"],
                )
                for banned in ("工位", "教室", "书房", "通勤", "扫地", "拖地", "洗碗", "洗衣服", "买菜", "做饭", "收拾房间"):
                    self.assertNotIn(
                        banned, slot.get("location", ""), f"{hour} 点给地点安了身份"
                    )
                    self.assertNotIn(banned, slot["event"], f"{hour} 点事件里安了身份")

    def test_daytime_follows_hours(self):
        slot = dynamic_segment(cfg(), {}, now_minute=10 * 60, step=15, seed=["bot", "d"])
        self.assertTrue(slot["event"])
        self.assertTrue(slot["start"] < slot["end"])


class ScheduleServiceTest(unittest.IsolatedAsyncioTestCase):
    def build(
        self,
        config=None,
        providers=None,
        global_provider=None,
        monotonic=None,
        body=None,
        random_source=None,
        moment=FIXED_MOMENT,
        gate=None,
    ):
        conf = config or cfg()
        self.conf = conf
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        store = ScopeStore(tmp)
        store.load(moment.strftime("%Y-%m-%d"), conf.cycle_length)
        log = RecordingLogger()
        ctx = FakeContext(chat_providers=list(providers or []), global_provider=global_provider)
        resolver = ProviderResolver(ctx, log)
        clock_source = monotonic or time.monotonic
        gateway = LLMGateway(resolver, lambda: self.conf, log, clock_source, gate=gate)
        clock = FrozenClock(moment)
        service = ScheduleService(
            store.scope,
            lambda: self.conf,
            clock,
            logger=log,
            monotonic=clock_source,
            body_provider=body,
            random_source=random_source,
            persona_provider=_test_persona,
        )
        service.set_resolver_gateway(resolver, gateway)
        return service, store, log

    async def test_read_path_is_sync_and_never_touches_provider(self):
        provider = FakeProvider("p", reply=seg_reply(), delay=10.0)
        service, store, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        slots = service.current_slots()  # 同步调用，绝不 await
        self.assertEqual(slots, [], "没有段就是没有段，不拿模板凑一整天")
        self.assertEqual(service.source, SOURCE_TEMPLATE)
        self.assertEqual(provider.calls, 0, "读路径不允许调用模型")
        self.assertIsNone(store.get("today_date"), "读路径不落盘")

    async def test_current_slot_returns_something_usable(self):
        service, _, _ = self.build()
        slot = service.current_slot(minutes=13 * 60)
        self.assertIn("event", slot)
        self.assertTrue(slot["event"])

    async def test_first_segment_installs_and_covers_now(self):
        provider = FakeProvider("p", reply=seg_reply(minutes=85))
        service, store, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        self.assertTrue(await service.ensure_fresh())
        self.assertEqual(service.source, SOURCE_LLM)
        segs = service.segments()
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["start"], "09:00")
        self.assertEqual(segs[0]["end"], "10:25")
        self.assertEqual(store.get("schedule_source"), SOURCE_LLM)
        activity = service.current_activity()
        self.assertEqual(activity["name"], "去超市买菜")
        self.assertEqual(activity["remaining_minutes"], 85)

    async def test_continue_extends_without_new_entry(self):
        provider = FakeProvider("p", reply=seg_reply(event="改海报", minutes=60))
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()
        service._clock.advance(minutes=30)
        provider.reply = continue_reply(minutes=90)
        self.assertTrue(await service.ensure_fresh(force=True))
        segs = service.segments()
        self.assertEqual(len(segs), 1, "接着做同一件事不该拆成两段")
        self.assertEqual(segs[0]["start"], "09:00")
        self.assertEqual(segs[0]["end"], "11:00", "09:30 决定再做 90 分钟：11:00")

    async def test_change_truncates_previous_segment(self):
        provider = FakeProvider("p", reply=seg_reply(event="改海报", minutes=90))
        service, _, _ = self.build(
            cfg(schedule_provider_name="p", schedule_time_granularity="15min"), [provider]
        )
        await service.ensure_fresh()  # 09:00-10:30 改海报
        service._clock.advance(minutes=40)  # 09:40
        provider.reply = seg_reply(event="去公司楼下取快递", minutes=30)
        self.assertTrue(await service.ensure_fresh(force=True))
        segs = service.segments()
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["start"], "09:00")
        self.assertEqual(segs[0]["end"], "09:40", "旧活动段在实际刷新时刻收尾")
        self.assertEqual(segs[1]["start"], "09:40")
        self.assertEqual(segs[1]["event"], "去公司楼下取快递")

    async def test_expired_segment_regenerates(self):
        provider = FakeProvider("p", reply=seg_reply(minutes=25))
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()  # 09:00-09:25（保留 25 分钟真实活动）
        self.assertFalse(service.refresh_due())
        service._clock.advance(minutes=31)  # 09:31 已过完
        self.assertTrue(service.refresh_due())
        provider.reply = seg_reply(event="回消息", minutes=40)
        self.assertTrue(await service.ensure_fresh())
        self.assertEqual(len(service.segments()), 2)

    async def test_gap_after_long_downtime_is_not_backfilled(self):
        """停机几小时后回来：旧段不顺延补窟窿——那段时间她做了什么没人知道。"""
        provider = FakeProvider("p", reply=seg_reply(minutes=60))
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()  # 09:00-10:00
        service._clock.advance(minutes=6 * 60)  # 15:00
        provider.reply = seg_reply(event="接着干活", minutes=60)
        self.assertTrue(await service.ensure_fresh())
        segs = service.segments()
        self.assertEqual(segs[0]["end"], "10:00", "旧段保持原样，不被拉长到 15:00")
        self.assertEqual(segs[1]["start"], "15:00")

    async def test_short_gap_is_not_backfilled(self):
        """短空档也不许拿旧事件去填：填了就是编造时长。

        一段按实际时长结束后，等待下一次决策的空档必须保留，不能顺延旧段。
        """
        provider = FakeProvider("p", reply=seg_reply(event="倒杯水", minutes=5))
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()  # 09:00-09:05（清醒下限 5）
        service._clock.advance(minutes=60)  # 10:00，隔了 55 分钟
        provider.reply = seg_reply(event="回消息", minutes=30)
        self.assertTrue(await service.ensure_fresh())
        segs = service.segments()
        self.assertEqual(segs[0]["end"], "09:05", "旧段保持 5 分钟，不许被顺延拉长")
        self.assertEqual(segs[1]["start"], "10:00")
        self.assertEqual(len(segs), 2, "空档不补段，也不改旧段")

    async def test_sleep_segment_is_not_interrupted_or_rerolled(self):
        provider = FakeProvider("p", reply=seg_reply(event="睡觉", minutes=480))
        service, _, _ = self.build(
            cfg(schedule_provider_name="p", schedule_change_chance=100), [provider]
        )
        await service.ensure_fresh()  # 09:00-17:00 睡觉
        for _ in range(8):
            service._clock.advance(minutes=15)
            self.assertFalse(service.refresh_due(), "睡眠段不重排或越线打断")
        self.assertEqual(provider.calls, 1)

    async def test_legacy_roll_chance_zero_keeps_current_segment(self):
        provider = FakeProvider("p", reply=seg_reply(minutes=180))
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()
        for _ in range(4):
            service._clock.advance(minutes=15)
            self.assertFalse(service.refresh_due(), "当前段未结束且无清醒段触发条件：继续手头的事")
        self.assertEqual(provider.calls, 1)

    async def test_legacy_roll_probability_keeps_active_segment_until_boundary(self):
        provider = FakeProvider("p", reply=seg_reply(minutes=180))
        service, _, _ = self.build(
            cfg(schedule_provider_name="p", schedule_change_chance=100), [provider]
        )
        await service.ensure_fresh()
        service._clock.advance(minutes=15)
        self.assertFalse(service.refresh_due())
        self.assertEqual(len(service.segments()), 1)
        self.assertEqual(provider.calls, 1)
        service._clock.advance(minutes=165)
        self.assertTrue(service.refresh_due(), "只在当前段自然结束后生成下一段")
        provider.reply = continue_reply(minutes=60)
        self.assertTrue(await service.ensure_fresh())
        self.assertEqual(provider.calls, 2)

    async def test_random_source_and_event_do_not_replace_active_segment(self):
        provider = FakeProvider("p", reply=seg_reply(minutes=180))

        def unexpected_roll():
            raise AssertionError("active segment must not trigger a random roll")

        service, _, _ = self.build(
            cfg(schedule_provider_name="p", schedule_change_chance=30),
            [provider],
            random_source=unexpected_roll,
        )
        await service.ensure_fresh()
        service._event_phrase = "刚有人来找她"
        service._event_at = service._clock.now().timestamp()
        service._clock.advance(minutes=5)
        self.assertFalse(service.refresh_due())
        service._clock.advance(minutes=5)
        self.assertFalse(service.refresh_due())
        service._clock.advance(minutes=6)
        self.assertFalse(service.refresh_due(), "普通来访留到下一段生成时参考")
        self.assertEqual(provider.calls, 1)

    async def test_hunger_waits_for_boundary_then_promotes_next_slot_to_meal_attempt(self):
        provider = FakeProvider("p", reply=seg_reply(event="改报表", minutes=180))
        readings = {"hunger": 40.0}
        service, _, _ = self.build(
            cfg(schedule_provider_name="p"), [provider], body=lambda: dict(readings)
        )
        await service.ensure_fresh()
        original = service.segments()[0].copy()
        readings["hunger"] = 90.0
        service._clock.advance(minutes=15)
        self.assertFalse(service.refresh_due(), "饥饿不截断正在进行的活动段")
        self.assertEqual(service.segments()[0], original)
        self.assertEqual(provider.calls, 1)
        service._clock.advance(minutes=165)
        self.assertTrue(service.refresh_due(), "当前段结束后再安排下一段")
        provider.reply = seg_reply(event="去图书馆", minutes=60)
        self.assertTrue(await service.ensure_fresh())
        segments = service.segments()
        self.assertEqual(segments[0]["end"], "12:00")
        self.assertEqual(segments[-1]["start"], "12:00")
        self.assertEqual(segments[-1]["event"], "尝试找时间吃点东西")
        self.assertNotIn("图书馆", segments[-1]["event"])

    async def test_hunger_does_not_turn_a_new_sleep_slot_into_a_meal(self):
        provider = FakeProvider(
            "p",
            reply=seg_reply(event="睡觉", minutes=180, location="卧室", energy_rate=0.1),
        )
        service, _, _ = self.build(
            cfg(schedule_provider_name="p"), [provider], body=lambda: {"hunger": 95.0}
        )
        await service.ensure_fresh()
        self.assertEqual(service.segments()[-1]["event"], "睡觉")
        self.assertEqual(service.segments()[-1]["start"], "09:00")
        self.assertEqual(provider.calls, 1)

    async def test_body_values_travel_into_the_prompt(self):
        provider = FakeProvider("p", reply=seg_reply())
        readings = {"energy": 55.0, "hunger": 60.0, "sleep_pressure": 70.0, "sleep_debt": 2.0}
        service, _, _ = self.build(
            cfg(schedule_provider_name="p"), [provider], body=lambda: dict(readings)
        )
        await service.ensure_fresh()
        prompt = provider.last_kwargs.get("prompt") or ""
        self.assertIn("【她此刻的身体参考数值】", prompt)
        self.assertIn("精力：55", prompt)
        self.assertIn("饥饿：60", prompt)
        self.assertIn("不是必须满足的条件", prompt)

        readings.update({"energy": 20.0, "hunger": 90.0})
        service._clock.advance(minutes=120)
        provider.reply = seg_reply(event="接着弄", minutes=40)
        await service.ensure_fresh(force=True)
        prompt = provider.last_kwargs.get("prompt") or ""
        self.assertIn("精力：20", prompt, "重排时该拿到新的活值")
        self.assertIn("饥饿：90", prompt)

    async def test_prompt_carries_history_and_prev(self):
        provider = FakeProvider("p", reply=seg_reply(event="改海报", minutes=60))
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()  # 09:00-10:00 改海报
        service._clock.advance(minutes=61)
        provider.reply = seg_reply(event="回消息和对进度", minutes=45)
        await service.ensure_fresh()
        prompt = provider.last_kwargs.get("prompt") or ""
        self.assertIn("已经过完的时段", prompt)
        self.assertIn("09:00-10:00 改海报", prompt)
        self.assertIn("已经 61 分钟", prompt)

    async def test_sleep_crosses_midnight_via_carry(self):
        """23:00 决定睡到 07:00：今天截到 24:00，明天 00:00 起由结转接上，零点不问模型。"""
        evening = datetime(2026, 8, 22, 23, 0, tzinfo=TZ)
        provider = FakeProvider("p", reply=seg_reply(event="睡觉", minutes=480))
        service, store, _ = self.build(cfg(schedule_provider_name="p"), [provider], moment=evening)
        await service.ensure_fresh()
        segs = service.segments()
        self.assertEqual(segs[-1]["end"], "24:00")
        self.assertEqual(store.get("segment_carry", {}).get("end"), "07:00")
        # 睡眠窗口要按完整的一觉算：23:00→07:00
        window = sleep_window_minutes(service.current_slots())
        self.assertEqual(window, (23 * 60, 7 * 60))

        # 跨过午夜
        service._clock.advance(minutes=90)  # 次日 00:30
        self.assertEqual(service._clock.today_str(), "2026-08-23")
        segs = service.segments()
        self.assertEqual(len(segs), 1, "结转接成今天的第一段")
        self.assertEqual(segs[0]["start"], "00:00")
        self.assertEqual(segs[0]["end"], "07:00")
        self.assertEqual(service.active_segment()["event"], "睡觉")
        self.assertFalse(service.refresh_due(), "还在睡：不生成")
        self.assertEqual(provider.calls, 1, "零点不需要再问一次模型")
        self.assertEqual(service.status()["wake_at"], "07:00")

    async def test_failure_keeps_current_segment_and_backs_off(self):
        provider = FakeProvider("p", reply=seg_reply(minutes=30))
        clock = FakeClock()
        service, _, _ = self.build(
            cfg(
                schedule_provider_name="p",
                schedule_provider_cooldown_minutes=30,
                schedule_retry_interval_seconds=0,
            ),
            [provider],
            monotonic=clock,
        )
        await service.ensure_fresh()
        self.assertEqual(service.source, SOURCE_LLM)

        provider.error = RuntimeError("down")
        service._clock.advance(minutes=31)  # 段过完
        self.assertTrue(service.request_refresh(force=True), "显式手动刷新仍可强制投递")
        await service._task
        self.assertGreater(service.retry_after, 0, "失败后应进入退避窗口")
        self.assertTrue(service.segments(), "模型挂了也要按身体现算一段，不留白")
        self.assertEqual(service.source, SOURCE_TEMPLATE)

        calls = provider.calls
        for _ in range(10):
            if service.request_refresh():  # 本地段占着位时仍会投递，但退避期内不砸模型
                await service._task
        self.assertEqual(provider.calls, calls, "退避窗口内不再砸模型")

        clock.advance(30 * 60 + 1)
        provider.error = None
        provider.reply = seg_reply(event="回过神来干活", minutes=60)
        self.assertTrue(service.request_refresh(force=True))
        await service._task
        self.assertEqual(service.source, SOURCE_LLM, "退避一过就让模型接手")
        self.assertGreater(provider.calls, calls)

    async def test_llm_failure_with_active_segment_keeps_it(self):
        """模型失败但手上这段还没做完：接着做手上的事，不换也不留白。"""
        provider = FakeProvider("p", reply=seg_reply(event="改海报", minutes=120))
        service, _, _ = self.build(
            cfg(schedule_provider_name="p", schedule_retry_interval_seconds=0), [provider]
        )
        await service.ensure_fresh()
        provider.error = RuntimeError("down")
        service._clock.advance(minutes=15)
        changed = await service.ensure_fresh(force=True)
        self.assertTrue(changed, "force 失败时按身体现算一段也算决定了")
        segs = service.segments()
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["event"], "改海报")
        self.assertEqual(segs[0]["end"], "09:15", "旧段被截到新段起点")

    async def test_single_flight_under_concurrency(self):
        provider = FakeProvider("p", reply=seg_reply(), delay=0.05)
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        results = await asyncio.gather(*(service.ensure_fresh() for _ in range(10)))
        self.assertEqual(provider.calls, 1, "10 个并发请求只应产生 1 次模型调用")
        self.assertEqual(sum(1 for r in results if r), 1)

    async def test_unparsable_reply_backs_off(self):
        junk = FakeProvider("p", reply="我今天很忙，没法决定哦～")
        service, _, _ = self.build(
            cfg(schedule_provider_name="p", schedule_retry_interval_seconds=0), [junk]
        )
        # 解析失败也要按身体现算一段（不留白），同时进退避
        self.assertTrue(await service.ensure_fresh())
        self.assertEqual(service.source, SOURCE_TEMPLATE)
        self.assertTrue(service.segments(), "解析失败不留白：本地兜底排一段")
        self.assertIn("无法解析", service.last_error)
        self.assertGreater(service.retry_after, 0, "解析失败同样进退避，否则每 30 秒砸一次模型")

    async def test_use_llm_schedule_off_never_calls_model(self):
        provider = FakeProvider("p", reply=seg_reply())
        service, _, _ = self.build(
            cfg(schedule_provider_name="p", use_llm_schedule=False), [provider]
        )
        self.assertTrue(await service.ensure_fresh())
        self.assertEqual(provider.calls, 0)
        self.assertEqual(service.source, SOURCE_TEMPLATE)
        self.assertTrue(service.segments(), "本地也要排得出一段")
        service._clock.advance(minutes=120)
        self.assertTrue(await service.ensure_fresh())
        self.assertEqual(provider.calls, 0, "无模型模式永远不砸模型")

    async def test_seed_first_segment(self):
        service, _, _ = self.build()
        self.assertTrue(service.seed_first_segment())
        self.assertFalse(service.seed_first_segment(), "已有段就不重种")
        segs = service.segments()
        self.assertEqual(len(segs), 1)
        self.assertTrue(segs[0]["event"])

    async def test_legacy_full_day_schedule_is_truncated_to_now(self):
        """旧版整表日程升级：还没到的时段读的时候丢掉，未来不预存。"""
        service, store, _ = self.build()
        store.set("today_date", FIXED_TODAY)
        store.set(
            "daily_schedule",
            [
                {"start": "00:00", "end": "08:00", "event": "睡眠", "energy_rate": 0.15},
                {"start": "08:00", "end": "09:00", "event": "洗漱早餐", "energy_rate": 0.05},
                {"start": "09:00", "end": "12:00", "event": "上午工作", "energy_rate": -0.1},
                {"start": "12:00", "end": "18:00", "event": "下午安排", "energy_rate": -0.08},
                {"start": "18:00", "end": "24:00", "event": "休闲", "energy_rate": 0.02},
            ],
        )
        store.set("schedule_source", SOURCE_LLM)
        segs = service.segments()
        self.assertEqual([s["event"] for s in segs], ["睡眠", "洗漱早餐", "上午工作"])
        self.assertEqual(service.active_segment()["event"], "上午工作")
        self.assertFalse(service.refresh_due(), "当前段还在：升级当天无缝接上")

    async def test_new_day_without_carry_starts_fresh(self):
        provider = FakeProvider("p", reply=seg_reply(event="昨天的最后一段", minutes=60))
        service, store, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()
        service._clock.advance(minutes=16 * 60)  # 次日 01:00
        self.assertEqual(service.segments(), [], "跨天没有结转：昨天那段不算今天的")
        self.assertTrue(service.refresh_due())
        provider.reply = seg_reply(event="刚起没多久，弄点吃的", minutes=40)
        self.assertTrue(await service.ensure_fresh())
        prompt = provider.last_kwargs.get("prompt") or ""
        self.assertIn("昨天的收尾", prompt, "新一天的第一段要能看到昨天的收尾")

    async def test_request_refresh_spawns_once(self):
        provider = FakeProvider("p", reply=seg_reply(), delay=0.05)
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        self.assertTrue(service.request_refresh())
        self.assertFalse(service.request_refresh(), "已有任务在跑时不应叠加")
        await asyncio.sleep(0.2)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(service.source, SOURCE_LLM)
        await service.aclose()

    async def test_request_refresh_closes_coroutine_when_spawn_raises(self):
        """L-4：投递函数抛异常时协程必须 close，且返回 False（不能泄漏 + 谎报成功）。"""
        service, _, log = self.build()

        async def never_runs():
            return True

        coro = never_runs()
        service.ensure_fresh = lambda **kw: coro

        def boom(_coro, _name):
            raise RuntimeError("投递失败")

        service._spawn = boom
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            ok = service.request_refresh(force=True)
            gc.collect()

        self.assertFalse(ok, "投递失败必须返回 False，不能报成功")
        self.assertIsNone(service._task, "投递失败不该留下任务")
        self.assertIsNone(coro.cr_frame, "协程必须被 close（否则永远不 await）")
        self.assertEqual(
            [w for w in caught if "never awaited" in str(w.message)],
            [],
            "泄漏的协程会触发 'coroutine was never awaited'",
        )
        self.assertIn("日程刷新投递失败", log.text("warning"))

    async def test_request_refresh_closes_coroutine_when_spawn_returns_none(self):
        """L-4：`_spawn` 返回 None（投递被丢弃）时同样 close 并返回 False。"""
        service, _, _ = self.build()

        async def never_runs():
            return True

        coro = never_runs()
        service.ensure_fresh = lambda **kw: coro
        service._spawn = lambda _coro, _name: None

        self.assertFalse(service.request_refresh(force=True), "没拿到任务就不能报成功")
        self.assertIsNone(service._task)
        self.assertIsNone(coro.cr_frame, "spawn 返回 None 时同样要 close 协程")

    async def test_aclose_cancels_inflight(self):
        provider = FakeProvider("p", reply=seg_reply(), delay=5.0)
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        service.request_refresh()
        await asyncio.sleep(0.01)
        await service.aclose()
        self.assertFalse(service.generating)

    async def test_status_report(self):
        provider = FakeProvider("p", reply=seg_reply(event="改海报", minutes=60))
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()
        status = service.status()
        self.assertEqual(status["source"], SOURCE_LLM)
        self.assertEqual(status["date"], today())
        self.assertEqual(status["slots"], 1)
        self.assertIn("改海报", status["active"])
        self.assertEqual(status["activity"]["name"], "改海报")
        self.assertEqual(status["generated_at"], "2026-08-22 09:00:00")
        self.assertEqual(status["last_error"], "")
        self.assertFalse(status["generating"], "空闲时不该报告正在生成")
        self.assertFalse(status["pending_today"])

    async def test_generating_flag_tracks_actual_call(self):
        provider = FakeProvider("p", reply=seg_reply(), delay=0.1)
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        self.assertFalse(service.generating)
        task = asyncio.create_task(service.ensure_fresh())
        await asyncio.sleep(0.03)
        self.assertTrue(service.generating, "模型调用飞行中应为 True")
        self.assertTrue(service.status()["generating"])
        await task
        self.assertFalse(service.generating)
        self.assertFalse(service.status()["generating"])

    async def test_generating_resets_after_failure(self):
        provider = FakeProvider("p", error=RuntimeError("down"))
        service, _, _ = self.build(cfg(schedule_provider_name="p"), [provider])
        await service.ensure_fresh()
        self.assertFalse(service.generating, "失败后也必须复位")

    async def test_force_bypasses_backoff(self):
        clock = FakeClock()
        broken = FakeProvider("p", error=RuntimeError("down"))
        conf = cfg(schedule_provider_name="p", schedule_retry_interval_seconds=0)
        service, _, _ = self.build(conf, [broken], monotonic=clock)
        await service.ensure_fresh()
        before = broken.calls
        await service.ensure_fresh(force=True, ignore_cooldown=True)
        self.assertGreater(broken.calls, before, "/重置日程 应能绕过退避窗口")

    async def test_success_clears_backoff(self):
        provider = FakeProvider("p", error=RuntimeError("down"))
        service, _, _ = self.build(
            cfg(schedule_provider_name="p", schedule_retry_interval_seconds=0), [provider]
        )
        await service.ensure_fresh()
        self.assertGreater(service.retry_after, 0)
        provider.error = None
        provider.reply = seg_reply()
        await service.ensure_fresh(force=True, ignore_cooldown=True)
        self.assertEqual(service.retry_after, 0)


class ThrottleTest(unittest.IsolatedAsyncioTestCase):
    """调用节流：没人用的后台日程不该一直烧模型。

    每个用例都按 core_instance._schedule_loop 的真实节奏跑满 24 小时
    （每 30 秒问一次），而不是只断言某一次调用。
    """

    TICK = 30
    TICKS_PER_DAY = 24 * 60 * 60 // 30

    async def run_day(self, conf, provider, gate, *, chat_every_minutes=0, bots=1):
        services = []
        for _ in range(bots):
            tmp = Path(tempfile.mkdtemp()) / "state.json"
            store = ScopeStore(tmp)
            store.load(FIXED_MOMENT.strftime("%Y-%m-%d"), conf.cycle_length)
            log = RecordingLogger()
            ctx = FakeContext(chat_providers=[provider])
            resolver = ProviderResolver(ctx, log)
            clock = FrozenClock(FIXED_MOMENT)
            service = ScheduleService(
                store.scope, lambda: conf, clock, logger=log, monotonic=gate._mono,
                persona_provider=_test_persona,
            )
            service.set_resolver_gateway(
                resolver,
                LLMGateway(resolver, lambda: conf, log, gate._mono, gate=gate),
            )
            service.seed_first_segment()
            services.append((service, clock))

        # 空闲静默按角色判（审核 main.py 6）：闸门全局一份，「有人说话」必须记在
        # 具体角色名下，否则这里模拟的对话松不开任何一个角色的静默。
        role_ids = [str(getattr(svc._scope, "role_id", "") or "") for svc, _ in services]
        for i in range(self.TICKS_PER_DAY):
            gate._mono.advance(self.TICK)
            gate._wall.advance(self.TICK)
            if chat_every_minutes and (i * self.TICK) % (chat_every_minutes * 60) == 0:
                for rid in role_ids:
                    gate.note_interaction(role_id=rid)
            for service, clock in services:
                clock.advance(seconds=self.TICK)
                await service.ensure_fresh()
        return services[0][0]

    def build(self, **overrides):
        # 必须真的指到一个存在的 provider：否则「零调用」会因为根本调不通而假绿。
        conf = cfg(
            schedule_provider_name="p",
            schedule_allow_global_fallback=False,
            **overrides,
        )
        gate = CallGate(
            lambda: conf, wall_clock=FakeClock(86400.0), monotonic=FakeClock(86400.0)
        )
        provider = FakeProvider("p", reply=seg_reply())
        return conf, gate, provider

    async def assert_reachable(self, conf, gate, provider):
        """先证明这条链路调得通，后面的「零调用」才有意义。"""
        service, _store, _log = self.build_and_service(conf, gate, provider)
        await service.ensure_fresh(force=True, ignore_cooldown=True)
        self.assertEqual(provider.calls, 1, "测试链路本身必须能调通模型")
        provider.calls = 0
        return service

    async def test_idle_day_costs_nothing(self):
        """全天零互动：一次模型都不该调。这是本次改动的核心承诺。"""
        conf, gate, provider = self.build(llm_idle_silence_minutes=60)
        await self.assert_reachable(conf, gate, provider)
        await self.run_day(conf, provider, gate)
        self.assertEqual(provider.calls, 0, "没人用就不该调模型")

    async def test_idle_still_leaves_her_with_a_schedule(self):
        """静默不等于空白：本地模板必须把日程接上，不能让她「还没决定」。"""
        conf, gate, provider = self.build(llm_idle_silence_minutes=60)
        service = await self.run_day(conf, provider, gate)
        self.assertTrue(service.segments(), "静默期间也要有段可做")
        self.assertIsNotNone(service.active_segment())

    async def test_talking_releases_the_throttle(self):
        conf, gate, provider = self.build(llm_idle_silence_minutes=60)
        await self.run_day(conf, provider, gate, chat_every_minutes=45)
        self.assertGreater(provider.calls, 0, "有人在用时日程必须能跟上")
        self.assertLessEqual(provider.calls, 32, "每 45 分钟一次互动不该超过约 32 次")

    async def test_min_interval_caps_frequency_even_when_talking(self):
        """一直有人在聊时，硬上限是「最小间隔」而不是掷骰。"""
        conf, gate, provider = self.build(
            llm_idle_silence_minutes=60, schedule_min_interval_minutes=30
        )
        await self.run_day(conf, provider, gate, chat_every_minutes=1)
        self.assertLessEqual(provider.calls, 48, "30 分钟间隔 = 一天最多 48 次")

    async def test_many_bots_share_one_budget(self):
        """多 bot 场景：所有 bot 共用一份每日预算，不是各算各的。

        刻意不跑满一整天：墙钟跨过零点预算会按设计重置，那会把「共享」这件事
        测成「每天各自一份」。这里只验证跨 bot 的额度是同一份。
        """
        conf, gate, provider = self.build(
            llm_idle_silence_minutes=0,
            schedule_min_interval_minutes=0,
            llm_daily_call_budget=10,
        )
        fleet = [self.build_and_service(conf, gate, provider) for _ in range(5)]

        async def one_round(index):
            service, _store, _log = fleet[index % len(fleet)]
            # 推进到 refresh_due 真的为 True。段边界是对齐到粒度的，推进固定时长
            # 不保证正好用完那一段，那样这个测试会静默地少调几次、断言反而更松。
            # 走的是正常路径，不能用 force+ignore_cooldown——那条本来就绕过节流。
            for _ in range(12):
                service._clock.advance(minutes=60)
                if service.refresh_due():
                    break
            self.assertTrue(service.refresh_due(), "该轮到生成而没轮到，测试前提不成立")
            await service.ensure_fresh()

        # v3.1.28 起模型自审层删了：一段日程只问一次模型（生成那一次）。
        total = lambda: provider.calls
        for expected in range(1, 6):
            await one_round(expected - 1)
            self.assertEqual(provider.calls, expected)
            self.assertEqual(total(), expected, "v3.1.28 起一段只问一次模型")
        # 预算花光之后：照样轮到她该排日程（refresh_due 为真），但一次都不许再调。
        for extra in range(5):
            await one_round(5 + extra)
        self.assertEqual(provider.calls, 10, "5 个 bot 加起来也只能花掉 10 次预算")
        self.assertEqual(total(), 10, "预算上限管的是真实调用次数，审查也算")
        self.assertEqual(gate.used_today, 10)

    async def test_gated_skip_does_not_enter_provider_backoff(self):
        """被节流不是 provider 故障：不能因此进 30 分钟退避，否则「一说话就恢复」失效。"""
        conf, gate, provider = self.build(llm_idle_silence_minutes=60)
        service, _store, _log = self.build_and_service(conf, gate, provider)
        await service.ensure_fresh()  # 从未互动 → 被静默挡下
        self.assertEqual(provider.calls, 0)
        self.assertEqual(service.retry_after, 0.0, "节流不该进退避")
        self.assertEqual(service.last_error, "", "节流不是错误，不该挂在诊断里")

    async def test_no_chat_providers_does_not_enter_backoff(self):
        """v3.1.13：AstrBot 刚启动、对话模型还没注册完时，日程别烧 30 分钟退避。

        以前按「配置错」处理：记硬失败 + provider 冷却 30 分钟，于是每次重启后头半小时
        日程生成全挂、回落模板，社交层拿到的素材就变成「睡一觉 / 侧躺 / 喝水」。
        """
        conf, gate, _provider = self.build(llm_idle_silence_minutes=0)
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        store = ScopeStore(tmp)
        store.load(FIXED_MOMENT.strftime("%Y-%m-%d"), conf.cycle_length)
        log = RecordingLogger()
        ctx = FakeContext(chat_providers=[])
        resolver = ProviderResolver(ctx, log)
        clock = FrozenClock(FIXED_MOMENT)
        service = ScheduleService(
            store.scope, lambda: conf, clock, logger=log, monotonic=gate._mono
        )
        service.set_resolver_gateway(
            resolver, LLMGateway(resolver, lambda: conf, log, gate._mono, gate=gate)
        )
        await service.ensure_fresh(force=True, ignore_cooldown=True)
        self.assertEqual(service.retry_after, 0.0, "还没有可用模型时不该进退避")
        self.assertTrue(service.last_error, "失败原因要留着，方便排查")

    def build_and_service(self, conf, gate, provider):
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        store = ScopeStore(tmp)
        store.load(FIXED_MOMENT.strftime("%Y-%m-%d"), conf.cycle_length)
        log = RecordingLogger()
        ctx = FakeContext(chat_providers=[provider])
        resolver = ProviderResolver(ctx, log)
        clock = FrozenClock(FIXED_MOMENT)
        service = ScheduleService(
            store.scope, lambda: conf, clock, logger=log, monotonic=gate._mono,
            persona_provider=_test_persona,
        )
        service.set_resolver_gateway(
            resolver, LLMGateway(resolver, lambda: conf, log, gate._mono, gate=gate)
        )
        service.seed_first_segment()
        return service, store, log

    async def test_user_initiated_refresh_bypasses_throttle(self):
        """/重置日程 是用户此刻的明确要求，不能被静默规则驳回。"""
        conf, gate, provider = self.build(llm_idle_silence_minutes=60)
        service, _store, _log = self.build_and_service(conf, gate, provider)
        changed = await service.ensure_fresh(force=True, ignore_cooldown=True)
        self.assertTrue(changed)
        self.assertEqual(provider.calls, 1)

    async def test_manual_refresh_still_pays_the_daily_budget(self):
        """/重置日程 绕开的是**节奏**（空闲静默、最小间隔），不是**额度**。

        额度是硬约束：绕开它等于开了个不限量的口子——反复点这条命令就能把当天的
        调用预算撞穿，而 `/拟人诊断` 里看不出任何痕迹（旧实现压根不计数）。
        """
        from humanoid.config import HumanoidConfig as _Cfg
        from humanoid.llm import PURPOSE_SCHEDULE, CallGate

        conf = _Cfg.from_raw({
            "llm_daily_call_budget": 1,
            "llm_idle_silence_minutes": 60,     # 静默开着：手动请求必须绕开它
            "schedule_min_interval_minutes": 60,
            "schedule_free_planning": False,    # 测旧节流，关闭自由日程
        })
        gate = CallGate(lambda: conf)
        # 没人跟她说过话 → 静默与间隔都该拦
        self.assertFalse(gate.check(PURPOSE_SCHEDULE).allowed, "默认就该被静默拦下")
        # 手动请求：绕开静默与间隔（此刻没人看着，但管理员明确要求了）
        manual = gate.check(PURPOSE_SCHEDULE, budget_only=True)
        self.assertTrue(manual.allowed, f"手动请求不该被静默驳回：{manual.describe()}")
        gate.consume(PURPOSE_SCHEDULE)
        # 额度用完之后，手动请求也一样要停
        again = gate.check(PURPOSE_SCHEDULE, budget_only=True)
        self.assertFalse(again.allowed, "预算用完后手动请求也该被挡")
        self.assertIn("已用完", again.detail)

    async def test_throttle_fully_disabled_restores_old_behaviour(self):
        """三项都置 0 时行为跟改动前一致：节流是可关的，不是硬编码。"""
        conf, gate, provider = self.build(
            llm_idle_silence_minutes=0,
            schedule_min_interval_minutes=0,
            llm_daily_call_budget=0,
            schedule_change_chance=30,
        )
        await self.run_day(conf, provider, gate)
        self.assertGreater(provider.calls, 20, "关掉节流就该回到旧的高频行为")


class TestInterruption(unittest.TestCase):
    """「中途被打断 / 去干点别的」以前完全没有，现在有一条人工触发口。"""

    def _service(self, **overrides):
        conf = cfg(**overrides)
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        store = ScopeStore(tmp)
        store.load(FIXED_MOMENT.strftime("%Y-%m-%d"), conf.cycle_length)
        log = RecordingLogger()
        clock = FrozenClock(FIXED_MOMENT)
        service = ScheduleService(
            store.scope, lambda: conf, clock, logger=log, monotonic=lambda: 10_000.0
        )
        service.seed_first_segment()
        return service

    def test_midsegment_replacement_starts_now_and_preserves_remaining_time(self):
        service = self._service(granularity_minutes=15)
        original = {
            "start": "09:00",
            "end": "09:30",
            "event": "整理书架",
            "location": "书房",
            "emotion": "专注",
            "energy_rate": -0.02,
        }
        service._scope.update_self(today_date=FIXED_TODAY, daily_schedule=[original])
        service._clock.advance(minutes=10)
        now_minute = 9 * 60 + 10

        replacement = service._slot_from_slate(
            service.config,
            now_minute,
            original,
            [{"event": "改海报", "location": "书桌", "minutes": 30}],
        )

        self.assertIsNotNone(replacement)
        self.assertEqual(replacement["start"], "09:10")
        self.assertEqual(replacement["end"], "09:40")
        service._append_segment(replacement, FIXED_TODAY)

        segments = service.segments()
        self.assertEqual(segments[0]["end"], "09:10")
        self.assertEqual(segments[1]["start"], "09:10")
        self.assertEqual(segments[1]["event"], "改海报")
        suspended = service._suspended_slot()
        self.assertEqual(suspended["event"], "整理书架")
        self.assertEqual(suspended["remaining_minutes"], 20)

    def test_latest_starting_visible_overlap_wins_in_both_storage_orders(self):
        rows = [
            {"start": "08:00", "end": "12:00", "event": "整理书架", "location": "书房"},
            {"start": "09:00", "end": "11:00", "event": "喝茶", "location": "厨房"},
        ]
        for stored in (rows, list(reversed(rows))):
            with self.subTest(stored=stored):
                service = self._service()
                service._scope.update_self(today_date=FIXED_TODAY, daily_schedule=stored)
                service._clock.advance(minutes=30)
                self.assertEqual(service.active_segment()["event"], "喝茶")

    def test_same_event_merges_into_selected_active_slot_not_ended_tail(self):
        service = self._service(granularity_minutes=15)
        service._scope.update_self(today_date=FIXED_TODAY, daily_schedule=[
            {"start": "08:00", "end": "12:00", "event": "整理书架", "location": "书房"},
            {"start": "09:00", "end": "10:30", "event": "读完一章书", "location": "客厅"},
        ])
        service._clock.advance(minutes=90)
        service._append_segment({
            "start": "10:30", "end": "11:30", "event": "整理书架",
            "location": "书房", "emotion": "专注", "energy_rate": -0.02,
        }, FIXED_TODAY)
        active = [slot for slot in service.segments() if slot["event"] == "整理书架"]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["start"], "08:00")
        self.assertEqual(active[0]["end"], "11:30")
        self.assertFalse(service._suspended_slot(), "同一件事续接不应记成被打断")

    def test_rolling_append_drops_future_slot_before_same_event_merge(self):
        service = self._service(granularity_minutes=15)
        service._scope.update_self(today_date=FIXED_TODAY, daily_schedule=[
            {"start": "09:00", "end": "10:00", "event": "整理书架", "location": "书房"},
            {"start": "10:00", "end": "11:00", "event": "整理书架", "location": "书房"},
        ])
        service._clock.advance(minutes=30)
        service._append_segment({
            "start": "09:30", "end": "10:30", "event": "整理书架",
            "location": "书房", "energy_rate": -0.02,
        }, FIXED_TODAY)
        slots = service.segments()
        self.assertEqual(len(slots), 1, "滚动重排应丢弃未来段并续接当前段")
        self.assertEqual((slots[0]["start"], slots[0]["end"]), ("09:00", "10:30"))

    def test_interruption_makes_a_midsegment_refresh_due(self):
        """没有打断时，一段进行中有概率才重排；有人来找她则直接给一个时机。"""
        service = self._service(schedule_min_interval_minutes=0,
                                llm_idle_silence_minutes=0,
                                llm_daily_call_budget=0,
                                schedule_change_chance=0)  # 旧版兼容值
        self.assertFalse(service._consume_interruption())
        service.note_interruption()
        self.assertTrue(service.refresh_due(), "有人来找她时应该给一个可重排的时机")

    def test_interruption_is_consumed_once(self):
        service = self._service(schedule_min_interval_minutes=0, llm_idle_silence_minutes=0,
                                llm_daily_call_budget=0, schedule_change_chance=0)
        service.note_interruption()
        self.assertTrue(service._consume_interruption())
        self.assertFalse(service._consume_interruption(), "一次打断只能顶一次重排")

    def test_interruption_has_a_cooldown(self):
        """过了安静间隔，但离上次来访不足 1 小时：仍不算。"""
        clock = [100_000.0]
        service = self._service()
        service._monotonic = lambda: clock[0]
        service.note_interruption()
        self.assertTrue(service._consume_interruption())
        clock[0] += 2700.0  # 安静 45 分钟（刚好过线），但冷却未到
        service.note_interruption()
        self.assertFalse(service._consume_interruption(), "冷却期内的第二次来访不算数")
        clock[0] += 2700.0  # 再安静 45 分钟：这次冷却过了
        service.note_interruption()
        self.assertTrue(service._consume_interruption(), "过了冷却就该重新算一次")

    def test_burst_traffic_does_not_rearm(self):
        """很多人同时聊、消息不断时：消息没断过就不算「有人来访」。

        这是多用户部署下的关键比例尺——上一条私聊还热着，就不该反复重排。
        一直有人说话时它自然不触发；安静下来后的第一条才可能算。
        """
        clock = [100_000.0]
        service = self._service()
        service._monotonic = lambda: clock[0]
        service.note_interruption()          # 首条：上一条是 None，算来访
        self.assertTrue(service._consume_interruption())
        for _ in range(3):                   # 之后每 10 分钟来一条：没有安静过
            clock[0] += 600.0
            service.note_interruption()
            self.assertFalse(service._consume_interruption(), "消息没断过，不该再来一次来访")
        clock[0] += 3000.0                   # 安静 50 分钟（>45），又来一条
        service.note_interruption()
        self.assertTrue(service._consume_interruption(), "打破安静的消息该算一次来访")

    def test_group_messages_are_not_visits(self):
        """群消息不是「有人来找她说话」：不记来访，也不动私聊的安静刻度。"""
        service = self._service()
        service.note_interruption(is_group=True)
        self.assertFalse(service._consume_interruption())
        self.assertIsNone(service._last_message_at, "群消息不该刷新私聊安静刻度")

    def test_stale_interruption_expires(self):
        """「刚刚」不能对着几小时前的事说：过期标记作废并清掉。"""
        clock = [100_000.0]
        service = self._service()
        service._monotonic = lambda: clock[0]
        service.note_interruption()
        clock[0] += 3600.0 + 1
        self.assertFalse(service._consume_interruption(), "超过保鲜期的来访不该还算数")
        self.assertFalse(service._interrupt_at, "过期的标记要顺手清掉")

    def test_sleep_is_not_interrupted(self):
        """睡着时消息也不掀被子：多用户部署里夜里总有人发消息。"""
        service = self._service(schedule_min_interval_minutes=0,
                                llm_idle_silence_minutes=0,
                                llm_daily_call_budget=0,
                                schedule_change_chance=0)
        service._scope.update_self(daily_schedule=[{
            "start": "08:00", "end": "12:00", "event": "睡一觉",
            "location": "卧室", "emotion": "沉睡", "energy_rate": 0.15,
        }])
        self.assertFalse(service.refresh_due(), "睡着时本来就不重掷")
        service.note_interruption()
        self.assertFalse(service.refresh_due(), "有人发消息也不能掀被子")

    def test_interrupt_baseline_survives_a_restart(self):
        """#74：两个基准落盘；重启后的第一条私聊不该被当成「打破安静来找她」。"""
        conf = cfg()
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        store = ScopeStore(tmp)
        store.load(FIXED_MOMENT.strftime("%Y-%m-%d"), conf.cycle_length)
        clock = FrozenClock(FIXED_MOMENT)
        first = ScheduleService(store.scope, lambda: conf, clock, monotonic=clock.timestamp)
        first.note_interruption()
        self.assertTrue(first._consume_interruption())
        self.assertIsInstance(store.get("schedule_interrupt_baseline"), dict,
                              "两个基准要随状态落盘")
        # 重启：同一份 state、新进程（monotonic 从 0 起），墙钟只走了 5 分钟。
        clock.advance(minutes=5)
        reborn = ScheduleService(store.scope, lambda: conf, clock, monotonic=lambda: 0.0)
        reborn.note_interruption()
        self.assertFalse(reborn._consume_interruption(),
                         "安静间隔还没过，重启不该把它清零")

    def test_future_baseline_is_clamped_to_now(self):
        """时钟被回拨时盘上的「未来」基准要夹到 now，不能留成未来。"""
        conf = cfg()
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        store = ScopeStore(tmp)
        store.load(FIXED_MOMENT.strftime("%Y-%m-%d"), conf.cycle_length)
        clock = FrozenClock(FIXED_MOMENT)
        store.scope.update_self(schedule_interrupt_baseline={
            "last_message_at": clock.timestamp() + 3600.0,
            "last_interrupt_at": clock.timestamp() + 3600.0,
        })
        service = ScheduleService(store.scope, lambda: conf, clock, monotonic=lambda: 0.0)
        self.assertEqual(service._last_message_at, 0.0, "未来基准要夹到 now")
        self.assertEqual(service._last_interrupt_at, 0.0)
        service.note_interruption()
        self.assertFalse(service._consume_interruption(),
                         "刚夹到 now 的基准等同于「刚刚才来过」：安静间隔未过")

    def test_no_baseline_on_disk_keeps_the_old_behaviour(self):
        service = self._service()
        self.assertIsNone(service._last_message_at)
        service.note_interruption()
        self.assertTrue(service._consume_interruption(), "首条私聊照旧算来访")
    def test_prompt_says_something_was_interrupted(self):
        from humanoid.services.schedule import segment_prompt
        conf = cfg()
        plain = segment_prompt(conf, now_text="14:00", weekday="周一")
        hit = segment_prompt(conf, now_text="14:00", weekday="周一", interrupted=True)
        self.assertNotIn("插曲", plain)
        self.assertIn("插曲", hit, "被打断时 prompt 要告诉模型")

    def test_prompt_discourages_template_and_naps(self):
        """一天不该是流程模板，午睡不是固定一站——这是「每个 bot 中午都睡」的对策。"""
        from humanoid.services.schedule import segment_prompt
        prompt = segment_prompt(cfg(), now_text="12:30", weekday="周三")
        self.assertIn("午睡", prompt)
        self.assertIn("流程模板", prompt)
        self.assertIn("打断", prompt)

    def test_day_cap_follows_config(self):
        """面板上填的 schedule_max_slots 必须真的生效（原来被写死的 48 压住）。"""
        from humanoid.services import schedule as schedule_mod
        self.assertGreaterEqual(schedule_mod.SEGMENTS_DAY_CAP, 96,
                                "硬上限不能低于面板可填的最大值")
        service = self._service(schedule_max_slots=96)
        for i in range(120):
            from humanoid.services.schedule import dynamic_segment
            slot = dynamic_segment(service.config, {}, now_minute=(i * 7) % 1440,
                                   step=5, seed=["x", i])
            service._append_segment(dict(slot), service._clock.today_str())
        n = len(service._segments_raw() if hasattr(service, "_segments_raw")
                else service._stored_slots())
        self.assertGreater(n, 48, "段上限被写死的 48 卡住了")
        self.assertLessEqual(n, 96)


class TestInterruptionIsNotLeaked(unittest.IsolatedAsyncioTestCase):
    """「来访」只能在**真的去生成**那一步被取走，否则会被白白吞掉。"""

    def _service(self, **overrides):
        conf = cfg(**overrides)
        tmp = Path(tempfile.mkdtemp()) / "state.json"
        store = ScopeStore(tmp)
        store.load(FIXED_MOMENT.strftime("%Y-%m-%d"), conf.cycle_length)
        log = RecordingLogger()
        clock = FrozenClock(FIXED_MOMENT)
        service = ScheduleService(
            store.scope, lambda: conf, clock, logger=log, monotonic=lambda: 10_000.0
        )
        service.seed_first_segment()
        return service

    async def test_not_consumed_when_it_never_reaches_the_model(self):
        """没有网关（或退避中）的一轮根本到不了模型层，来访要留着。

        旧实现把 `_consume_interruption()` 放在生成块**外面**，只要 refresh_due
        点头就被取走；这一次既没重排也没还回，来访直接丢了。
        """
        service = self._service(schedule_min_interval_minutes=0,
                                llm_idle_silence_minutes=0,
                                llm_daily_call_budget=0, schedule_change_chance=0)
        self.assertIsNone(service.gateway)
        service.note_interruption()
        await service.ensure_fresh()
        self.assertTrue(service._consume_interruption(), "到不了模型层的这一轮不该吞掉来访")

    async def test_not_consumed_in_pure_template_mode(self):
        """纯模板（不用大模型日程）时没有「让模型改主意」这一层，来访不该被取走。"""
        service = self._service(use_llm_schedule=False, schedule_min_interval_minutes=0,
                                llm_idle_silence_minutes=0,
                                llm_daily_call_budget=0, schedule_change_chance=0)
        service.note_interruption()
        await service.ensure_fresh()
        self.assertTrue(service._consume_interruption(), "纯模板模式下不该把来访吞掉")

    async def test_restored_unchanged_when_gated(self):
        """生成被闸门挡回时：原样还回（保留原始时间戳，不重新计时）。"""
        class _GatedGateway:
            def __init__(self):
                self.gate = SimpleNamespace(
                    check=lambda *a, **k: SimpleNamespace(allowed=True)
                )
                self.last_prompt = ""

            async def generate(self, **kw):
                self.last_prompt = kw.get("prompt", "")
                return LLMResult(ok=False, outcome=OUTCOME_GATED, detail="被节流")

        service = self._service()
        gateway = _GatedGateway()
        service.gateway = gateway
        service.note_interruption()
        original = service._interrupt_at
        self.assertGreater(original, 0.0)
        slot = await service._generate_segment(
            service.config, service._clock.now(), 9 * 60, None, 0, False,
            interrupted_ts=original,
        )
        self.assertIsNone(slot)
        self.assertEqual(service._interrupt_at, original, "还回时不能重新计时")
        self.assertIn("插曲", gateway.last_prompt, "被打断的信息要能到 prompt")


class SleepEndInPastTest(unittest.TestCase):
    """睡段的 end 写在过去：不能当成「明天同一钟点」排满 12 小时（#155）。"""

    def test_clock_typo_becomes_a_nap(self):
        # 现在 14:00，模型把 end 写成 13:00（已过）。旧写法 +24h 后被 12 小时上限截断，
        # 于是一句写错的 end 让她「睡」到第二天凌晨。
        self.assertEqual(_segment_minutes({"end": "13:00"}, 14 * 60, True), 90)

    def test_far_past_end_is_tomorrow(self):
        # 现在 23:00，end 写 05:00：过去 18 小时，够远，只能理解成明天 05:00 → 睡 6 小时。
        self.assertEqual(_segment_minutes({"end": "05:00"}, 23 * 60, True), 360)

    def test_awake_segment_unchanged(self):
        # 清醒段写在过去仍然按默认时长接上（原有行为，不受 #155 影响）。
        self.assertEqual(_segment_minutes({"end": "13:00"}, 14 * 60, False), 60)


if __name__ == "__main__":
    unittest.main()
