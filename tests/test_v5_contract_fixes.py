"""v5.0.0 Stage 1 止血回归：普通情绪单出口 consume、注入文字不含原始强度数值。"""

from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from humanoid.config import HumanoidConfig
from humanoid.core_instance import HumanoidCoreInstance
from humanoid.mind.events import EXPRESSED, NEW
from humanoid.state import StateStore
from tests.fakes import FakeContext, FrozenClock, RecordingLogger

TZ = ZoneInfo("Asia/Shanghai")
MOMENT = datetime(2026, 9, 26, 13, 3, tzinfo=TZ)


class _Base(unittest.TestCase):
    def core(self) -> HumanoidCoreInstance:
        store = StateStore(Path(tempfile.mkdtemp()) / "state.json", lambda: 0.01)
        store.load(MOMENT.strftime("%Y-%m-%d"), 28)
        config = HumanoidConfig.from_raw({"timezone_city": "北京"})
        core = HumanoidCoreInstance(
            role_id="bot1",
            state_store=store,
            config_provider=lambda: config,
            logger=RecordingLogger(),
            stop_event=asyncio.Event(),
            resolver=FakeContext(),
            gateway=None,
        )
        frozen = FrozenClock(MOMENT, city="北京")
        core.clock = frozen
        for name in ("schedule", "soma", "energy", "social", "process", "mood"):
            svc = getattr(core, name, None)
            if svc is not None and hasattr(svc, "_clock"):
                svc._clock = frozen
        return core


class SingleConsumeTest(_Base):
    def test_build_injection_consumes_emotion_exactly_once(self):
        core = self.core()
        core.mind.emotions.feel("42", "欣喜", 0.5, cause="TA来了", now=core.now_epoch())
        calls = []
        original = core.mind.emotions.summary

        def wrapper(user_id, now=None, *, consume=False):
            if consume:
                calls.append(user_id)
            return original(user_id, now, consume=consume)

        core.mind.emotions.summary = wrapper
        text = core.build_injection("42", is_group=False)
        self.assertEqual(len(calls), 1, "一轮 build_injection 只允许一个 consume=True 出口")
        self.assertIn("内心：", text, "情绪行不能因双重 consume 丢失")
        self.assertEqual(text.count("内心："), 1, "同一轮情绪只注入一次")

    def test_second_build_does_not_repeat_emotion(self):
        core = self.core()
        core.mind.emotions.feel("42", "欣喜", 0.5, cause="TA来了", now=core.now_epoch())
        first = core.build_injection("42", is_group=False)
        second = core.build_injection("42", is_group=False)
        self.assertIn("内心：", first)
        self.assertNotIn("内心：", second, "同一句在去重窗口内不应重复注入")


class EmotionTextTest(_Base):
    def test_summary_has_no_raw_float_or_percent(self):
        core = self.core()
        core.mind.emotions.feel("42", "焦虑", 0.22, cause="TA很久没回", now=core.now_epoch())
        line = core.mind.emotions.summary("42", core.now_epoch(), consume=False)
        self.assertTrue(line)
        self.assertIsNone(re.search(r"\d+\.\d+|%", line), f"情绪注入含原始数值：{line}")

    def test_strength_words_have_boundaries(self):
        from humanoid.mind.emotions import strength_word

        self.assertEqual(strength_word(0.0), "隐约")
        self.assertEqual(strength_word(0.299), "隐约")
        self.assertEqual(strength_word(0.30), "明显")
        self.assertEqual(strength_word(0.599), "明显")
        self.assertEqual(strength_word(0.60), "很强")
        self.assertEqual(strength_word(1.0), "很强")

    def test_default_config_and_old_state_without_mind_fields(self):
        config = HumanoidConfig.from_raw({})
        self.assertTrue(config.mind_runtime_enabled, "Runtime 默认应开启")
        core = self.core()
        # 旧状态没有 mind_emotion/mind_events 字段：不能报错，也不能凭空注入情绪。
        self.assertEqual(
            core.mind.emotions.summary("42", core.now_epoch(), consume=False), ""
        )
        text = core.build_injection("42", is_group=False)
        self.assertIsInstance(text, str)
        self.assertNotIn("内心：", text)


class MindOutboundCommitTest(_Base):
    def test_build_injection_reserves_and_send_success_commits(self):
        core = self.core()
        now = core.now_epoch()
        core.mind.events.add(
            "42", "share", topic="news", text="TA 说下周要面试", now=now
        )
        first = core.build_injection("42", is_group=False, turn_id="t1")
        second = core.build_injection("42", is_group=False, turn_id="t1")
        self.assertIn("面试", first)
        self.assertEqual(first.count("面试"), 1, "同一 turn 重复 build 不能重复注入事件")
        self.assertEqual(second.count("面试"), 1)
        row = core.mind.events._read("42", core.mind.events.EVENTS_KEY)[0]
        self.assertEqual(row["state"], NEW, "构建提示词不能直接表达事件")
        self.assertEqual(row["reserved_by"], "t1")
        # 发送失败：只释放预留，事件保留。
        core.note_mind_outbound(
            "42", "下周要面试，加油", turn_id="t1", sent_ok=False, now=now + 1
        )
        row = core.mind.events._read("42", core.mind.events.EVENTS_KEY)[0]
        self.assertEqual(row["state"], NEW)
        self.assertEqual(row["reserved_by"], "")
        # 下一轮重新预留；真实发送成功且文本相关才 EXPRESSED。
        core.build_injection("42", is_group=False, turn_id="t2")
        core.note_mind_outbound(
            "42", "下周要面试，加油", turn_id="t2", sent_ok=True, now=now + 2
        )
        row = core.mind.events._read("42", core.mind.events.EVENTS_KEY)[0]
        self.assertEqual(row["state"], EXPRESSED)

    def test_unrelated_success_releases_without_consuming(self):
        core = self.core()
        now = core.now_epoch()
        core.mind.events.add(
            "42", "share", topic="news", text="TA 说下周要面试", now=now
        )
        core.build_injection("42", is_group=False, turn_id="t1")
        core.note_mind_outbound(
            "42", "今天天气不错", turn_id="t1", sent_ok=True, now=now + 1
        )
        row = core.mind.events._read("42", core.mind.events.EVENTS_KEY)[0]
        self.assertEqual(row["state"], NEW)
        self.assertEqual(row["reserved_by"], "")


if __name__ == "__main__":
    unittest.main()
