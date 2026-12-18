"""v3.1.18：她自己的状态——知道，但不必每轮都说出口。

三件事：

* **整体心境**（`schedule_content.overall_mood`）：只看她自己的身体，给一个标签 +
  一句依据，不看任何一个人的好感；没到阈值就什么都不给。
* **余韵**（`ScheduleService.note_intimate`）：
  亲密场景真的发生过才记一条，日程里不排、不写、不当素材；只在她自己的状态里留
  一句「身子还软着」。
* **感知门**（`main._asks_about_self`）：她一直知道自己的日子，但每轮都报备就成了
  表演——只有对方问到她本人时才把「她自己的情况」递进去。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from humanoid.emotion import EmotionLayer
from humanoid.llm import LLMGateway, ProviderResolver
from humanoid.services.schedule import (
    ScheduleService,
    _step_for,
    segment_prompt,
    segment_start,
)
from humanoid.services.schedule_content import (
    build_slate,
    content_issues,
    fix_hint,
    overall_mood,
)

from .fakes import FakeContext, FakeProvider, FrozenClock, RecordingLogger, ScopeStore
from .test_main_integration import main_module as plugin_main
from .test_schedule import cfg, seg_reply

if plugin_main is None:  # pragma: no cover - 取决于运行环境
    raise unittest.SkipTest("main.py 加载失败，跳过自身状态用例")

TZ = ZoneInfo("Asia/Shanghai")
FIXED_TODAY = "2026-08-22"
FIXED_MOMENT = datetime(2026, 8, 22, 9, 0, tzinfo=TZ)


class ContentFilterTest(unittest.TestCase):
    """日程内容硬准入：设备与含糊词判得出来、候选里剔得掉、重写提示说得清。"""

    def test_device_terms_are_reported(self):
        self.assertIn("设备:手机", content_issues("半夜拿着手机刷了半天"))
        self.assertIn("含糊:手边", content_issues("手边放着东西"))

    def test_daily_words_are_not_flagged(self):
        """「抱」「亲」这种日常词不禁。"""
        self.assertEqual(content_issues("抱了一会儿，又亲了一下额头"), [])
        self.assertEqual(content_issues("牵着她的手在院子里站了会儿"), [])

    def test_fix_hint_explains_the_issue(self):
        hint = fix_hint(content_issues("拿着手机看消息"))
        self.assertIn("手机", hint)
        self.assertIn("换一件", hint)

    def test_slate_drops_flagged_candidates(self):
        items = build_slate(
            [
                {"event": "半夜拿着手机刷了半天", "location": "卧室", "minutes": 30},
                {"event": "把被子抱出去晒", "location": "阳台", "minutes": 20},
            ]
        )
        self.assertEqual([item["event"] for item in items], ["把被子抱出去晒"])


class OverallMoodTest(unittest.TestCase):
    """整体心境：只从身体推，不看好感。"""

    def test_quiet_body_gives_nothing(self):
        label, reason = overall_mood(
            {
                "sleep_debt": 0.0,
                "last_sleep_hours": 7.5,
                "sleep_pressure": 20.0,
                "hunger": 10.0,
                "discomfort": 0.0,
                "arousal": 30.0,
            }
        )
        self.assertEqual((label, reason), ("", ""))

    def test_empty_body_gives_nothing(self):
        self.assertEqual(overall_mood({}), ("", ""))
        self.assertEqual(overall_mood(None), ("", ""))

    def test_sleep_debt(self):
        label, reason = overall_mood({"sleep_debt": 2.5, "last_sleep_hours": 7.5})
        self.assertIn("没睡够", label)
        self.assertIn("2.5", reason)

    def test_short_last_night(self):
        label, reason = overall_mood({"last_sleep_hours": 4.0})
        self.assertIn("没睡够", label)
        self.assertIn("4", reason)

    def test_sleep_pressure(self):
        label, _ = overall_mood({"last_sleep_hours": 7.5, "sleep_pressure": 85.0})
        self.assertIn("撑不住", label)

    def test_hunger(self):
        label, _ = overall_mood({"last_sleep_hours": 7.5, "hunger": 75.0})
        self.assertIn("发空", label)

    def test_affection_does_not_change_it(self):
        """日程是她自己的日子：别人的好感不该把这一天变成「心情很好的一天」。"""
        label, _ = overall_mood(
            {"last_sleep_hours": 7.5, "affection": 100.0, "libido": 100.0}
        )
        self.assertEqual(label, "")


class FlexibleGranularityTest(unittest.TestCase):
    """默认粒度改成 flexible：不再把起点对齐到 15 分钟。"""

    def test_default_is_flexible(self):
        conf = cfg()
        self.assertEqual(conf.schedule_time_granularity, "flexible")
        self.assertEqual(conf.granularity_minutes, 0)

    def test_segment_start_keeps_the_real_minute(self):
        self.assertEqual(segment_start(487, 0), 487)  # 08:07 不被推到 08:00
        self.assertEqual(segment_start(487, 15), 480)  # 显式设 15 分钟仍对齐

    def test_step_for_handles_zero(self):
        # flexible 下 step 退化成 1：起点就是此刻，不再向下对齐。
        self.assertEqual(_step_for(60, 0), 1)
        self.assertEqual(_step_for(61, 15), 15)
        # 段比刻度短时也不用粗刻度，否则起点会退回到上一段里。
        self.assertEqual(_step_for(10, 15), 1)


class PromptBlocksTest(unittest.TestCase):
    """两块文本进 prompt：有才出现，空就连标题都没有。"""

    def render(self, **kwargs):
        conf = cfg()
        return segment_prompt(
            conf,
            now_text="09:00",
            weekday="六",
            body={"energy": 60.0, "hunger": 10.0, "sleep_pressure": 20.0},
            **kwargs,
        )

    def test_absent_when_empty(self):
        prompt = self.render()
        self.assertNotIn("【她今天整体】", prompt)
        self.assertNotIn("【她身上的状态】", prompt)

    def test_mood_block(self):
        prompt = self.render(mood="心里发空（饿了大半天还没正经吃东西）")
        self.assertIn("【她今天整体】", prompt)
        self.assertIn("心里发空", prompt)

    def test_private_things_stay_out_of_the_schedule_rule(self):
        prompt = self.render()
        self.assertIn("日程里不写私密这类事", prompt)


class SceneBackgroundTest(unittest.TestCase):
    """亲密场景开头接得上她刚才在做的事（读侧）。"""

    def make(self, slot):
        layer = object.__new__(EmotionLayer)
        layer._core = SimpleNamespace(schedule=SimpleNamespace(current_slot=lambda: slot))
        return layer

class SelfStateGateTest(unittest.TestCase):
    """「她自己的情况」只在对方问到她本人时才给。"""

    def note(self, said):
        core = _StubCore(
            segments=[
                {"event": "把晾干的衣服收进来叠好", "start": "07:00", "end": "07:40"},
                {"event": "在厨房弄点吃的", "start": "07:40", "end": "08:20"},
            ],
            snapshot={"last_sleep_hours": 5.5, "sleep_debt": 1.0},
        )
        return plugin_main._state_note(core, "u1", "她", "他", False, said)

    def test_gate_words(self):
        for said in ("你今天过得怎么样", "睡得好吗", "身体还好吗", "心情怎么样"):
            self.assertTrue(plugin_main._asks_about_self(said), said)
        for said in ("今天天气怎么样", "在吗", "帮我查个东西"):
            self.assertFalse(plugin_main._asks_about_self(said), said)

class EmptyScheduleDoesNotCrashTest(unittest.IsolatedAsyncioTestCase):
    """没有日程数据时那几条新链路都要安静地返回空，不抛。"""

