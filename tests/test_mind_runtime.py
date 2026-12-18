"""Mind Runtime：事件生命周期、情绪动力学与复读护栏。"""

from __future__ import annotations

import unittest

from humanoid.mind.emotions import MISSING_WORDS, ONTOLOGY, REQUIRED_WORDS, EmotionRuntime
from humanoid.mind.events import ACTIVE, EXPRESSED, EventStore
from humanoid.mind.runtime import MindRuntime


class _Cfg:
    mind_runtime_enabled = True


class _Scope:
    def __init__(self) -> None:
        self.users: dict = {}

    def peek_user(self, uid, key, default=None):
        return (self.users.get(uid) or {}).get(key, default)

    def set_user(self, uid, key, value):
        self.users.setdefault(uid, {})[key] = value


class _Core:
    def __init__(self) -> None:
        self.config = _Cfg()
        self._scope = _Scope()

    def now_epoch(self) -> float:
        return 1_000_000.0


class OntologyTest(unittest.TestCase):
    def test_required_words_all_present(self):
        self.assertEqual(len(REQUIRED_WORDS), 100)
        self.assertEqual(MISSING_WORDS, [])
        self.assertEqual(len(ONTOLOGY), 100)


class EmotionTest(unittest.TestCase):
    def test_feel_decays_over_time(self):
        scope = _Scope()
        emo = EmotionRuntime(scope)
        t0 = 1_000_000.0
        emo.feel("u", "焦虑", 0.9, cause="测试", now=t0)
        before = emo.top("u", t0)[0]["intensity"]
        after = emo.top("u", t0 + 6 * 3600)[0]["intensity"]
        self.assertGreater(before, after)
        self.assertGreater(after, 0.0)

    def test_opposite_emotions_suppress_each_other(self):
        scope = _Scope()
        emo = EmotionRuntime(scope)
        t0 = 1_000_000.0
        emo.feel("u", "焦虑", 0.8, now=t0)
        emo.feel("u", "欣喜", 0.8, now=t0)
        top = {row["word"]: row["intensity"] for row in emo.top("u", t0, limit=5)}
        self.assertLess(top["焦虑"], 0.8)

    def test_summary_not_repeated_within_window(self):
        scope = _Scope()
        emo = EmotionRuntime(scope)
        t0 = 1_000_000.0
        emo.feel("u", "期待", 0.5, cause="TA要来了", now=t0)
        first = emo.summary("u", t0, consume=True)
        second = emo.summary("u", t0 + 60, consume=True)
        self.assertTrue(first)
        self.assertEqual(second, "")
        third = emo.summary("u", t0 + 1300, consume=True)
        self.assertTrue(third)

    def test_appraise_text(self):
        scope = _Scope()
        emo = EmotionRuntime(scope)
        emo.appraise_text("u", "谢谢你，真可爱", now=1_000_000.0)
        words = [row["word"] for row in emo.top("u", 1_000_000.0, limit=5)]
        self.assertIn("感激", words)


class EventTest(unittest.TestCase):
    def test_lifecycle_add_present_express_retire(self):
        scope = _Scope()
        store = EventStore(scope)
        t0 = 1_000_000.0
        ev = store.add("u", "share", topic="news", text="TA 说下周要面试", now=t0)
        self.assertIsNotNone(ev)
        self.assertEqual(store.live("u", t0)[0]["state"], "new")
        store.mark_presented("u", [ev["id"]], t0 + 1)
        self.assertEqual(store.live("u", t0 + 1, only_new=False)[0]["state"], ACTIVE)
        store.express("u", "面试加油", t0 + 2)
        self.assertEqual(store.live("u", t0 + 2, only_new=False), [])
        self.assertTrue(store.recently_expressed("u", "news", t0 + 3))
        self.assertEqual(store.recent_topics("u", t0 + 3)[-1]["text"], "面试加油")

    def test_same_topic_not_recreated_during_cooldown(self):
        scope = _Scope()
        store = EventStore(scope)
        t0 = 1_000_000.0
        ev = store.add("u", "share", topic="news", text="x", now=t0)
        store.mark_presented("u", [ev["id"]], t0)
        store.express("u", "说过了", t0 + 1)
        self.assertIsNone(store.add("u", "share", topic="news", text="x", now=t0 + 60))


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.core = _Core()
        self.mind = MindRuntime(self.core)
        self.t0 = 1_000_000.0

    def test_gap_is_parameter_not_injected_sentence(self):
        self.mind.observe_inbound("u", "我回来了", self.t0, gap_seconds=4 * 3600.0)
        text = self.mind.projection("u", now=self.t0)
        self.assertNotIn("小时", text)
        # v5 Stage 1：普通情绪由 PromptBuilder 唯一出口注入，投影只负责事件与护栏。
        self.assertIn("期待", self.mind.emotion_line("u", self.t0))
        self.assertTrue(self.mind.snapshot("u", self.t0)["live_events"])

    def test_outbound_retires_events(self):
        self.mind.events.add("u", "share", topic="news", text="TA 说下周要面试", now=self.t0)
        first = self.mind.projection("u", now=self.t0, turn_id="t1")
        self.assertIn("面试", first)
        self.mind.observe_outbound(
            "u", "下周要面试，加油", self.t0 + 1, turn_id="t1", commit=True
        )
        row = self.mind.events._read("u", self.mind.events.EVENTS_KEY)[0]
        self.assertEqual(row["state"], EXPRESSED)
        second = self.mind.projection("u", now=self.t0 + 2, turn_id="t2")
        self.assertNotIn("面试", second)

    def test_gap_question_gets_repeat_guard(self):
        self.mind.observe_inbound("u", "我回来了", self.t0, gap_seconds=4 * 3600.0)
        self.mind.observe_outbound("u", "你前头那四个小时到底去哪了还没说清呢", self.t0 + 10)
        text = self.mind.projection("u", now=self.t0 + 20)
        self.assertIn("不要在下一条里重复这个时间", text)

    def test_emotion_line_is_consumed_once(self):
        self.mind.observe_inbound("u", "谢谢你", self.t0)
        first = self.mind.emotion_line("u", self.t0)
        second = self.mind.emotion_line("u", self.t0 + 10)
        self.assertTrue(first)
        self.assertEqual(second, "")


if __name__ == "__main__":
    unittest.main()
